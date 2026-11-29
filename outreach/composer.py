"""Email composition and personalization."""
import re
from typing import Optional
from datetime import datetime

from core.models import Job
from intelligence.llm import LLMClient
from enrichment.profile_analyzer import ProfileAnalyzer
from observability.logger import get_logger
import config


logger = get_logger(__name__)


class EmailComposer:
    """
    Compose personalized job application emails.
    
    Philosophy:
    - Be specific to company and role
    - Avoid AI-sounding phrases
    - Keep it professional but human
    - Reference real achievements
    - Never spam
    """
    
    def __init__(self, use_llm: bool = True):
        self.use_llm = use_llm
        self.profile_analyzer = ProfileAnalyzer()
        
        # Analyze GitHub profile on init
        github_username = config.YOUR_GITHUB.split('/')[-1] if config.YOUR_GITHUB else None
        if github_username:
            self.profile_analyzer.analyze_github(github_username)
        
        if use_llm:
            try:
                self.llm = LLMClient()
            except Exception as e:
                logger.warning(f"LLM disabled, emails use the plain template: {e}")
                self.use_llm = False
    
    def compose_initial_email(self, job: Job) -> dict:
        """
        Compose initial application email.
        
        Returns:
            Dict with keys: subject, body, to
        """
        body = None
        profile_text = config.load_profile_text()

        # Preferred: LLM writes the email from the real resume text
        if self.use_llm and profile_text:
            body = self.llm.write_application_email(job, profile_text)
            if body:
                body = self._append_links(body)

        # Fallback: plain template filled from config
        if not body:
            body = self._personalize_template(self._get_template("initial"), job)

        body = self._tidy(body)
        subject = f"Application: {job.role} at {job.company}"

        return {
            "to": job.email,
            "subject": subject,
            "body": body
        }

    @staticmethod
    def _tidy(body: str) -> str:
        """Normalise unicode dashes/spaces from the LLM and collapse blank lines."""
        for ch in ("\u2010", "\u2011", "\u2012", "\u2013"):
            body = body.replace(ch, "-")
        body = body.replace("\u2014", " - ").replace("\u00a0", " ").replace("\u202f", " ")
        body = body.replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
        body = re.sub(r"\n{3,}", "\n\n", body)
        return body.strip() + "\n"

    @staticmethod
    def _links() -> list:
        """Profile links that are set and are not the .env.example placeholders."""
        placeholders = ("yourusername", "yourprofile", "yourportfolio")
        links = [
            ("GitHub", config.YOUR_GITHUB),
            ("LinkedIn", config.YOUR_LINKEDIN),
            ("Portfolio", config.YOUR_PORTFOLIO),
        ]
        return [
            (label, url) for label, url in links
            if url and not any(p in url.lower() for p in placeholders)
        ]

    def _append_links(self, body: str) -> str:
        """Insert profile links just above the sign-off."""
        links = self._links()
        if not links:
            return body
        link_block = "\n".join(f"- {label}: {url}" for label, url in links)
        marker = "\nBest,"
        if marker in body:
            head, tail = body.rsplit(marker, 1)
            return f"{head.rstrip()}\n\n{link_block}\n{marker}{tail}"
        return f"{body.rstrip()}\n\n{link_block}"

    def compose_followup_email(self, job: Job) -> dict:
        """Compose follow-up email."""
        template = self._get_template("followup")
        
        if self.use_llm:
            body = self.llm.personalize_email(
                job=job,
                template=template,
                hiring_manager=job.hiring_manager
            )
        else:
            body = self._personalize_template(template, job)
        
        subject = f"Following up: {job.role} at {job.company}"
        
        return {
            "to": job.email,
            "subject": subject,
            "body": body
        }
    
    def _get_template(self, template_type: str) -> str:
        """Get email template."""
        if template_type == "initial":
            return self._initial_template()
        elif template_type == "followup":
            return self._followup_template()
        else:
            raise ValueError(f"Unknown template type: {template_type}")
    
    def _initial_template(self) -> str:
        """Initial application email template (used when the LLM is unavailable)."""
        intro = f"I'm {config.YOUR_NAME}"
        if config.YOUR_TITLE:
            intro += f", a {config.YOUR_TITLE}"
        intro += "."

        skills = ", ".join(s.strip() for s in config.YOUR_SKILLS if s.strip())
        skills_line = f"\nI work mainly with {skills}.\n" if skills else ""

        links = "\n".join(f"- {label}: {url}" for label, url in self._links())
        links_section = f"\nYou can see my work here:\n{links}\n" if links else ""

        return f"""Hi,

{intro} I came across the {{{{role}}}} position at {{{{company}}}} and wanted to reach out directly.

{{{{relevant_projects}}}}{skills_line}
{{{{past_experience}}}}{links_section}
I'd welcome a short conversation about how I could contribute to {{{{company_end}}}}

Best,
{config.YOUR_NAME}"""

    def _followup_template(self) -> str:
        """Follow-up email template."""
        return f"""Hi,

I wanted to follow up on my application for the {{{{role}}}} position at {{{{company}}}}.

I remain very interested in this opportunity and would appreciate any update on the hiring process.

{{{{additional_context}}}}

Thank you for your time.

Best,
{config.YOUR_NAME}"""
    
    def _personalize_template(self, template: str, job: Job) -> str:
        """Simple template personalization without LLM."""
        # Replace placeholders
        body = template.replace("{{role}}", job.role)
        # At the end of a sentence avoid "Inc.." when the name already ends in "."
        body = body.replace("{{company_end}}", job.company if job.company.endswith(".") else job.company + ".")
        body = body.replace("{{company}}", job.company)
        
        # Get relevant projects
        relevant_projects = self.profile_analyzer.get_relevant_projects(
            job.role, 
            job.description, 
            max_projects=2
        )
        
        # Format projects
        if relevant_projects:
            project_text = "Some relevant projects:\n"
            for project in relevant_projects:
                tech = ", ".join(project.get('tech_stack', [])[:3])
                project_text += f"• {project['name']}: {project['description'][:70]}... (Tech: {tech})\n"
            body = body.replace("{{relevant_projects}}", project_text)
        else:
            body = body.replace("{{relevant_projects}}", "")
        
        # GitHub stats
        github_stats = ""
        if self.profile_analyzer.github_data:
            github_stats = f"{self.profile_analyzer.github_data['public_repos']} repos, {self.profile_analyzer.github_data['total_stars']} stars"
        body = body.replace("{{github_stats}}", github_stats)
        
        # Past experience
        past_exp = self._extract_past_experience()
        body = body.replace("{{past_experience}}", past_exp)
        
        # Additional context for follow-up
        body = body.replace(
            "{{additional_context}}",
            "I believe my background aligns well with the role requirements."
        )
        
        return body
    
    def _extract_past_experience(self) -> str:
        """Extract past work experience if available."""
        # This could extract from resume PDF in future
        # For now, return empty or add to config
        if config.YOUR_EXPERIENCE_YEARS > 0:
            return f"I have {config.YOUR_EXPERIENCE_YEARS} years of professional experience in software engineering.\n"
        return ""
