"""
Adapter de LinkedIn usando los endpoints públicos para invitados (sin login).
No usa la cuenta del usuario, así que no hay riesgo de restricción de cuenta.

Truco de ingeniería: LinkedIn permite filtrar por tipo de lugar de trabajo (f_WT).
Hacemos una búsqueda por cada modalidad para ETIQUETAR la modalidad de forma confiable,
en vez de adivinarla del texto.
"""
import logging
import time
from typing import List, Dict

from bs4 import BeautifulSoup

from config.search import SEARCH_KEYWORDS, SEARCH_LOCATION
from domain.enums import JobSource, Modality
from domain.models import JobListing
from .base import BaseJobAdapter, detect_modality, is_within_max_age_days, should_skip_candidate_title

logger = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"

# f_WT: 1 = presencial, 2 = remoto, 3 = híbrido  (orden = prioridad del candidato)
WORKPLACE_FILTERS = [("3", Modality.HIBRIDO), ("1", Modality.PRESENCIAL), ("2", Modality.REMOTO)]


class LinkedInGuestAdapter(BaseJobAdapter):
    request_delay = 1.0  # LinkedIn es sensible al ritmo de peticiones
    retry_delays = (2.0,)
    max_consecutive_rate_limits = 3
    max_search_seconds = 140.0
    max_runtime_seconds = 210.0

    def __init__(self, keywords: List[str] | None = None):
        super().__init__(name="LinkedIn")
        self.keywords = keywords or SEARCH_KEYWORDS

    @staticmethod
    def parse_search_results(html: str) -> List[Dict]:
        """Convierte el HTML de resultados en dicts básicos (id, título, empresa, ubicación, url)."""
        soup = BeautifulSoup(html, "html.parser")
        results = []
        for card in soup.select("li"):
            urn_el = card.select_one("[data-entity-urn]")
            title_el = card.select_one(".base-search-card__title")
            if not urn_el or not title_el:
                continue
            company_el = card.select_one(".base-search-card__subtitle")
            loc_el = card.select_one(".job-search-card__location")
            link_el = card.select_one("a.base-card__full-link")
            date_el = card.select_one("time")
            logo_img = card.select_one("img.artdeco-entity-image") or card.select_one("img")
            logo_url = None
            if logo_img:
                cand_logo = (logo_img.get("data-delayed-url") or logo_img.get("src") or "").strip()
                if cand_logo.startswith("http") and "static.licdn.com/aero-v1" not in cand_logo:
                    logo_url = cand_logo
            results.append({
                "job_id": urn_el["data-entity-urn"].split(":")[-1],
                "title": title_el.get_text(strip=True),
                "company": company_el.get_text(strip=True) if company_el else "No especificado",
                "company_logo_url": logo_url,
                "location": loc_el.get_text(strip=True) if loc_el else "Lima, Perú",
                "url": (link_el["href"].split("?")[0] if link_el else ""),
                "published_at": date_el.get("datetime") if date_el else None,
            })
        return results

    @staticmethod
    def parse_detail(html: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        desc = soup.select_one(".show-more-less-html__markup")
        criteria = [c.get_text(" ", strip=True) for c in soup.select(".description__job-criteria-item")]
        text = desc.get_text("\n", strip=True) if desc else ""
        if criteria:
            text += "\n\nCriterios LinkedIn: " + " | ".join(criteria)
        return text

    def fetch_listings(self, limit: int = 15, known_urls: set[str] | None = None) -> List[JobListing]:
        found: Dict[str, Dict] = {}
        skip_urls = set(known_urls or ())
        start_ts = time.monotonic()
        self._reset_rate_limit_state()

        def _collect_search(client, params: Dict, modality_val: Modality | None) -> int:
            resp = self._get(client, SEARCH_URL, params=params)
            if resp is None:
                return 0
            parsed_items = self.parse_search_results(resp.text)
            for item in parsed_items:
                if item["url"] in skip_urls:
                    continue
                if not is_within_max_age_days(item.get("published_at"), max_days=21):
                    continue
                if should_skip_candidate_title(item["title"]):
                    continue
                if item["job_id"] not in found and len(found) < limit:
                    item["modality"] = modality_val
                    found[item["job_id"]] = item
            return len(parsed_items)

        with self._client() as client:
            # 1) Búsquedas por palabra clave x modalidad (21 días / 3 semanas: f_TPR=r1814400)
            for kw_idx, keyword in enumerate(self.keywords[:12]):
                if (
                    len(found) >= limit
                    or self._is_rate_limited()
                    or self._budget_exceeded(start_ts, self.max_search_seconds)
                ):
                    break
                for wt, modality in WORKPLACE_FILTERS:
                    if (
                        len(found) >= limit
                        or self._is_rate_limited()
                        or self._budget_exceeded(start_ts, self.max_search_seconds)
                    ):
                        break
                    starts = (0, 25) if kw_idx < 4 else (0,)
                    for start in starts:
                        if (
                            len(found) >= limit
                            or self._is_rate_limited()
                            or self._budget_exceeded(start_ts, self.max_search_seconds)
                        ):
                            break
                        count = _collect_search(
                            client,
                            {
                                "keywords": keyword,
                                "location": SEARCH_LOCATION,
                                "f_WT": wt,
                                "f_TPR": "r1814400",  # Filtro oficial LinkedIn: últimas 3 semanas (21 días)
                                "sortBy": "DD",
                                "start": start,
                            },
                            modality,
                        )
                        if count < 10:
                            break

            # 2) Pasada sin f_WT para capturar vacantes sin modalidad etiquetada en LinkedIn
            for keyword in self.keywords[:16]:
                if (
                    len(found) >= limit
                    or self._is_rate_limited()
                    or self._budget_exceeded(start_ts, self.max_search_seconds)
                ):
                    break
                count = _collect_search(
                    client,
                    {
                        "keywords": keyword,
                        "location": SEARCH_LOCATION,
                        "f_TPR": "r1814400",
                        "sortBy": "DD",
                        "start": 0,
                    },
                    None,
                )
                if count == 0 and self._is_rate_limited():
                    break

            # 3) Detalle de cada vacante
            listings: List[JobListing] = []
            for item in found.values():
                if self._is_rate_limited() or self._budget_exceeded(start_ts, self.max_runtime_seconds):
                    break
                resp = self._get(client, DETAIL_URL.format(job_id=item["job_id"]))
                description = self.parse_detail(resp.text) if resp else ""
                if not description:
                    description = f"{item['title']} en {item['company']} ({item['location']}). Descripción no disponible."
                resolved_modality = item["modality"] or detect_modality(description)
                try:
                    listing = JobListing(
                        source=JobSource.LINKEDIN,
                        title=item["title"],
                        company=item["company"],
                        location=item["location"],
                        modality=resolved_modality,
                        url=item["url"] or f"https://www.linkedin.com/jobs/view/{item['job_id']}",
                        raw_description=description[:4000],
                        published_at=item["published_at"],
                        company_logo_url=item.get("company_logo_url"),
                    )
                    listing.compute_hash()
                    listings.append(listing)
                except Exception as e:
                    logger.warning(f"[LinkedIn] Vacante inválida {item.get('job_id')}: {e}")
        return listings
