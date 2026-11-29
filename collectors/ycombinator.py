"""Y Combinator jobs collector."""
import html
import json
import re
from typing import List, Optional, Tuple

import httpx

from core.models import Job
from collectors.base import BaseCollector
from observability.logger import get_logger
import config


logger = get_logger(__name__)


class YCombinatorCollector(BaseCollector):
    """
    Collect jobs from Y Combinator Work at a Startup.
    
    URL: https://www.ycombinator.com/jobs
    
    Strategy:
    - The jobs pages are Inertia.js apps: the listings are embedded as JSON
      in the root element's data-page attribute (props.jobPostings)
    - Read the general page plus the software-engineer role page
    """
    
    def __init__(self):
        super().__init__("ycombinator")
        self.base_url = "https://www.ycombinator.com"
    
    PAGES = ["/jobs", "/jobs/role/software-engineer"]

    def _collect_impl(self) -> List[Job]:
        """Collect YC job postings from the embedded page data."""
        jobs: List[Job] = []
        seen_ids = set()

        with httpx.Client(timeout=config.REQUEST_TIMEOUT, follow_redirects=True) as client:
            for path in self.PAGES:
                try:
                    response = client.get(
                        self.base_url + path,
                        headers={"User-Agent": config.USER_AGENT},
                    )
                    response.raise_for_status()
                except Exception as e:
                    logger.warning(f"YC page {path} failed: {e}")
                    continue

                for posting in self._extract_postings(response.text):
                    if posting.get("id") in seen_ids:
                        continue
                    seen_ids.add(posting.get("id"))
                    job = self._parse_posting(posting)
                    if job:
                        jobs.append(job)

        return jobs

    def _extract_postings(self, page_html: str) -> list:
        """Pull props.jobPostings out of the Inertia data-page attribute."""
        match = re.search(r'data-page="([^"]+)"', page_html)
        if not match:
            logger.warning("YC: data-page attribute not found (page layout changed?)")
            return []
        try:
            data = json.loads(html.unescape(match.group(1)))
        except json.JSONDecodeError as e:
            logger.warning(f"YC: could not parse data-page JSON: {e}")
            return []
        return data.get("props", {}).get("jobPostings", []) or []

    def _parse_posting(self, item: dict) -> Optional[Job]:
        """Convert one jobPostings entry into a Job."""
        title = (item.get("title") or "").strip()
        company = (item.get("companyName") or "").strip()
        url = item.get("url") or ""
        if not (title and company and url):
            return None
        if not url.startswith("http"):
            url = self.base_url + url

        salary_min, salary_max = self._parse_salary(item.get("salaryRange") or "")

        details = [
            item.get("companyOneLiner") or "",
            f"YC batch: {item['companyBatchName']}" if item.get("companyBatchName") else "",
            f"Type: {item['type']}" if item.get("type") else "",
            f"Experience: {item['minExperience']}" if item.get("minExperience") else "",
            f"Salary: {item['salaryRange']}" if item.get("salaryRange") else "",
            f"Equity: {item['equityRange']}" if item.get("equityRange") else "",
            f"Visa: {item['visa']}" if item.get("visa") else "",
            f"Skills: {', '.join(item['skills'])}" if item.get("skills") else "",
        ]

        return Job(
            company=company,
            role=title,
            source=self.name,
            job_url=url,
            description="\n".join(d for d in details if d),
            location=item.get("location") or "",
            salary_min=salary_min,
            salary_max=salary_max,
            company_stage="seed",  # YC companies are typically early stage
        )

    @staticmethod
    def _parse_salary(text: str) -> Tuple[Optional[int], Optional[int]]:
        """Parse '$175K - $225K' into (175000, 225000)."""
        values = []
        for num, suffix in re.findall(r"\$?\s*([\d.]+)\s*([KkMm]?)", text):
            try:
                value = float(num)
            except ValueError:
                continue
            value *= {"k": 1_000, "m": 1_000_000}.get(suffix.lower(), 1)
            values.append(int(value))
        if not values:
            return None, None
        return values[0], values[-1]
