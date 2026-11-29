"""LLM integration for job analysis (Groq API or local Ollama)."""
import httpx
import json
import re
import time
from datetime import datetime
from typing import Dict, Any, Optional

from core.models import Job
from observability.logger import get_logger
import config


logger = get_logger(__name__)


class LLMClient:
    """
    Client for LLM inference. Supports a hosted Groq API (no local model
    download) or a local Ollama server, selected by config.LLM_PROVIDER.

    Usage philosophy:
    - Use LLMs for understanding, not for filtering
    - Use LLMs for personalization, not for decisions
    - Always have a fallback if LLM fails
    - Cache LLM responses to avoid redundant calls
    """

    def __init__(self, provider: str = config.LLM_PROVIDER, timeout: int = config.LLM_TIMEOUT):
        self.provider = provider
        self.timeout = timeout
        self.client = httpx.Client(timeout=timeout)

        if provider == "groq":
            self.model = config.GROQ_MODEL
            if not config.GROQ_API_KEY:
                raise RuntimeError("LLM_PROVIDER=groq but GROQ_API_KEY is not set in .env")
            self.client.headers["Authorization"] = f"Bearer {config.GROQ_API_KEY}"
            logger.info(f"Using Groq model: {self.model}")
        elif provider == "ollama":
            self.host = config.OLLAMA_HOST
            self.model = config.OLLAMA_MODEL
            self._test_connection()
        else:
            raise ValueError(f"Unknown LLM_PROVIDER: {provider!r} (use 'groq' or 'ollama')")

    def _test_connection(self) -> None:
        """Check Ollama is running and has the model; raise if not usable."""
        try:
            response = self.client.get(f"{self.host}/api/tags")
            response.raise_for_status()
        except Exception as e:
            raise RuntimeError(
                f"Ollama not reachable at {self.host} ({e}). "
                "Set GROQ_API_KEY in .env, or run: ollama serve"
            ) from e

        installed = {m.get("name", "") for m in response.json().get("models", [])}
        wanted = self.model if ":" in self.model else f"{self.model}:latest"
        if wanted not in installed:
            raise RuntimeError(
                f"Ollama model '{self.model}' is not downloaded. "
                f"Set GROQ_API_KEY in .env, or run: ollama pull {self.model}"
            )
        logger.info(f"Ollama connected: {self.host} (model {self.model})")

    def generate(self, prompt: str, system: str = "") -> Optional[str]:
        """
        Generate text with the configured provider.

        Args:
            prompt: User prompt
            system: System prompt (optional)

        Returns:
            Generated text or None if failed
        """
        try:
            if self.provider == "groq":
                return self._generate_groq(prompt, system)
            return self._generate_ollama(prompt, system)
        except Exception as e:
            logger.error(f"{self.provider} generation failed: {e}")
            return None

    def _generate_groq(self, prompt: str, system: str) -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.7,
            "top_p": 0.9,
        }
        url = config.GROQ_BASE_URL.rstrip("/") + "/chat/completions"

        # Free tier is rate limited: on 429 wait as long as Groq asks, then retry
        for attempt in range(4):
            response = self.client.post(url, json=payload)
            if response.status_code != 429 or attempt == 3:
                break
            try:
                wait = float(response.headers.get("retry-after", "0"))
            except ValueError:
                wait = 0
            wait = min(max(wait, 2 * (attempt + 1)), 30)
            logger.info(f"Groq rate limit hit, retrying in {wait:.0f}s")
            time.sleep(wait)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"].strip()

    def _generate_ollama(self, prompt: str, system: str) -> str:
        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0.7,
                "top_p": 0.9,
            }
        }
        if system:
            payload["system"] = system

        response = self.client.post(f"{self.host}/api/generate", json=payload)
        response.raise_for_status()
        return response.json().get("response", "").strip()

    def analyze_job_description(self, job: Job) -> Dict[str, Any]:
        """
        Analyze job description for ambiguous requirements.
        
        Use case: When rule-based scoring is inconclusive
        """
        # No description or no LLM response means "no opinion", not "unsuitable":
        # returning {} leaves the rule-based score unchanged.
        if not job.description:
            return {}
        
        profile = config.load_profile_text(3000)
        candidate = (
            f"Candidate resume:\n{profile}" if profile else
            f"Your user is a {config.YOUR_TITLE} with {config.YOUR_EXPERIENCE_YEARS} years experience.\n"
            f"Skills: {', '.join(config.YOUR_SKILLS)}"
        )
        system = f"""You are a job analysis assistant.
{candidate}

Analyze if this job is a good fit. Be critical but fair.
Address the candidate as "you" (e.g. "your internship"); never use he/she/his/her.
Respond in JSON format with keys: suitable (bool), reason (str), concerns (list of str)."""
        
        prompt = f"""Job: {job.role} at {job.company}
Location: {job.location}

Description:
{job.description[:1000]}

Is this a good fit? Be specific about why or why not."""
        
        response = self.generate(prompt, system)
        
        if not response:
            return {}
        
        # Try to parse JSON response
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            # Fallback: extract from text
            return {
                "suitable": "yes" in response.lower() or "good fit" in response.lower(),
                "reason": response[:200],
                "concerns": []
            }
    
    def personalize_email(
        self,
        job: Job,
        template: str,
        hiring_manager: Optional[str] = None
    ) -> str:
        """
        Personalize email template for specific company/role.
        
        Use case: Make emails human and specific, not generic
        """
        system = f"""You are writing a professional job application email.
Your name: {config.YOUR_NAME}
Your title: {config.YOUR_TITLE}
Your background: {config.YOUR_EXPERIENCE_YEARS} years in software engineering

Write a natural, confident email. Reference the specific company and role.
Avoid buzzwords like "excited", "passionate", "thrilled".
Be direct and professional. Keep it under 150 words."""
        
        prompt = f"""Personalize this email template for:

Company: {job.company}
Role: {job.role}
To: {hiring_manager or "Hiring Manager"}

Template:
{template}

Write the complete email. Do not add subject line or signature."""
        
        response = self.generate(prompt, system)
        return response if response else template
    
    def write_application_email(self, job: Job, profile_text: str) -> Optional[str]:
        """
        Write a first application email grounded only in the candidate's resume.

        Returns the email body, or None if the LLM fails (caller uses the template).
        """
        system = """You write short cold job-application emails on behalf of a candidate.

Rules:
- Use ONLY facts from the candidate's resume. Never invent experience, numbers, skills or links.
- Pick the 2-3 resume facts most relevant to this specific role and company.
- Get tense right from the dates: a role whose end date is before today is finished (past tense, never "currently").
- 120-170 words in 3 short paragraphs. Plain text, no markdown, no bullet symbols other than "-".
- Start with "Hi," and end with "Best," on its own line followed by the candidate's name.
- No subject line. No placeholders like [Company] or {name}.
- Do not mention attachments; the caller adds links and the resume.
- Avoid filler such as "excited", "passionate", "thrilled", "I hope this email finds you well".
- Be direct: who they are, why this role, what they have built, ask for a short conversation."""

        prompt = f"""Today's date: {datetime.now():%B %d, %Y}

Candidate resume:
{profile_text}

Job:
Company: {job.company}
Role: {job.role}
Location: {job.location or "not given"}
Details: {(job.description or "not given")[:1200]}

Write the email body."""

        response = self.generate(prompt, system)
        if not response:
            return None
        # Reject output that still has template placeholders.
        if re.search(r"\[[A-Z][^\]]*\]|\{\{?\w+\}?\}", response):
            logger.warning("LLM email contained placeholders; using template instead")
            return None
        return response.strip()

    def extract_key_requirements(self, description: str) -> list:
        """
        Extract key requirements from job description.
        
        Use case: Understanding what really matters in the role
        """
        system = "Extract the top 5 key requirements from this job description. Return as a bullet list."
        
        prompt = f"Job description:\n{description[:800]}"
        
        response = self.generate(prompt, system)
        
        if not response:
            return []
        
        # Parse bullet points
        lines = [line.strip("- *•") for line in response.split("\n") if line.strip()]
        return lines[:5]
