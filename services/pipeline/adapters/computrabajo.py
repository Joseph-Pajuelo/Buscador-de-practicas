"""
Adapter de CompuTrabajo Perú (HTML renderizado en servidor).
Respeta robots.txt: solo usa las páginas de listado por palabra clave y el detalle de la oferta,
sin parámetros de filtro bloqueados (dis=, sal=, etc.).
"""
import logging
import re
import time
import unicodedata
from typing import List, Dict

from bs4 import BeautifulSoup

from config.search import SEARCH_KEYWORDS
from domain.enums import JobSource
from domain.models import JobListing
from .base import (
    BaseJobAdapter,
    detect_modality,
    extract_json_ld_date_posted,
    is_within_max_age_days,
    parse_relative_es_date,
    should_skip_candidate_title,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://pe.computrabajo.com"


def _slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class ComputrabajoAdapter(BaseJobAdapter):
    def __init__(self, keywords: List[str] | None = None):
        super().__init__(name="CompuTrabajo")
        self.keywords = keywords or SEARCH_KEYWORDS

    @staticmethod
    def parse_search_results(html: str) -> List[Dict]:
        soup = BeautifulSoup(html, "html.parser")
        results = []
        for art in soup.select("article.box_offer"):
            link = art.select_one("h2 a")
            if not link:
                continue
            company_el = art.select_one("a[offer-grid-article-company-url]") or art.select_one("p a")
            company_text = company_el.get_text(strip=True) if company_el else "Empresa confidencial"
            location_text = "Lima"
            for span in art.select("p.fs16 span.mr10, p.fs16 span"):
                cand = span.get_text(strip=True)
                if cand and cand != company_text and not re.match(r"^\d+([.,]\d+)?$", cand):
                    location_text = cand
                    break
            date_el = art.select_one("p.fs13, p.fc_aux, span.fc_aux")
            published_at = parse_relative_es_date(date_el.get_text(" ", strip=True)) if date_el else None
            results.append({
                "offer_id": art.get("data-id") or link["href"],
                "title": link.get_text(strip=True),
                "company": company_text,
                "location": location_text,
                "url": BASE_URL + link["href"].split("#")[0],
                "published_at": published_at,
            })
        return results

    @staticmethod
    def parse_detail(html: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        box = soup.select_one("div[div-link='oferta']") or soup.select_one("main")
        return box.get_text("\n", strip=True) if box else ""

    @staticmethod
    def parse_detail_logo(html: str) -> str | None:
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        for img in soup.select("img"):
            src = (img.get("src") or img.get("data-src") or "").strip()
            if "ii.ct-stc.com" in src and "logos/empresas" in src:
                normalized = "https:" + src if src.startswith("//") else src
                return normalized.replace(" ", "%20")
        return None

    def fetch_listings(self, limit: int = 15, known_urls: set[str] | None = None) -> List[JobListing]:
        found: Dict[str, Dict] = {}
        skip_urls = set(known_urls or ())
        start_ts = time.monotonic()
        with self._client() as client:
            for idx, keyword in enumerate(self.keywords):
                if len(found) >= limit or self._budget_exceeded(start_ts):
                    break
                url = f"{BASE_URL}/trabajo-de-{_slugify(keyword)}-en-lima"
                pages = (1, 2, 3) if idx < 12 else (1, 2)
                for page in pages:
                    if len(found) >= limit or self._budget_exceeded(start_ts):
                        break
                    resp = self._get(client, url, params={"p": page} if page > 1 else None)
                    if resp is None:
                        break
                    items = self.parse_search_results(resp.text)
                    if not items:
                        break
                    any_within_age = False
                    for item in items:
                        if item["url"] in skip_urls:
                            continue
                        if not is_within_max_age_days(item.get("published_at"), max_days=21):
                            continue
                        any_within_age = True
                        if should_skip_candidate_title(item["title"]):
                            continue
                        if item["offer_id"] not in found and len(found) < limit:
                            found[item["offer_id"]] = item
                    if len(items) < 15 or not any_within_age:
                        break

            listings: List[JobListing] = []
            for item in found.values():
                if self._budget_exceeded(start_ts):
                    break
                resp = self._get(client, item["url"])
                description = self.parse_detail(resp.text) if resp else ""
                logo_url = self.parse_detail_logo(resp.text) if resp else None
                published_at = item.get("published_at") or (
                    extract_json_ld_date_posted(resp.text) if resp else None
                )
                if not is_within_max_age_days(published_at, max_days=21):
                    continue
                if not description:
                    description = f"{item['title']} en {item['company']} ({item['location']})."
                salary_match = re.search(r"S/\.?\s*[\d,\.]+", description)
                try:
                    listing = JobListing(
                        source=JobSource.COMPUTRABAJO,
                        title=item["title"],
                        company=item["company"],
                        location=item["location"],
                        modality=detect_modality(description),
                        url=item["url"],
                        raw_description=description[:4000],
                        salary=salary_match.group(0) if salary_match else None,
                        published_at=published_at,
                        company_logo_url=logo_url,
                    )
                    listing.compute_hash()
                    listings.append(listing)
                except Exception as e:
                    logger.warning(f"[CompuTrabajo] Vacante inválida {item.get('url')}: {e}")
        return listings
