from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import List, Optional
import logging
import re
import time

import httpx

from domain.models import JobListing
from domain.enums import Modality

logger = logging.getLogger(__name__)

_PERU_TZ = timezone(timedelta(hours=-5))

_INTERNSHIP_MARKER_RE = re.compile(
    r"\b("
    r"practicante|practicantes|practicas|practica|"
    r"intern|internship|pasante|pasantia|becari[oa]|"
    r"preprofesional|pre\s*profesional|preprof|trainee"
    r")\b"
)

_NON_IT_PRACTICE_TITLE_RE = re.compile(
    r"\b("
    r"sst|seguridad\s+y\s+salud\s+en\s+el\s+trabajo|hse|ssoma|"
    r"logistica|almacen|supply\s+chain|despacho|comercio\s+exterior|aduanas|pricing\s+freight|"
    r"electricidad|electrotecnia|mecanica|refrigeracion|soldadura|mantenimiento\s+industrial|"
    r"quimica|biologia|farmacia|agronomia|ingenieria\s+civil|arquitectura|mineria|"
    r"recursos\s+humanos|rrhh|hrbp|talento\s+humano|seleccion\s+de\s+personal|"
    r"comercial|ventas|trade\s+marketing|community\s+manager|diseno\s+grafico|"
    r"sistema\s+integrado\s+de\s+gestion|sistemas\s+integrados\s+de\s+gestion"
    r")\b"
)

NON_LIMA_REGIONS_RE = re.compile(
    r"\b("
    r"arequipa|trujillo|cusco|cuzco|piura|chiclayo|lambayeque|la\s+libertad|"
    r"ica|huancayo|junin|tacna|cajamarca|puno|juliaca|loreto|iquitos|"
    r"ancash|chimbote|huaraz|ucayali|pucallpa|tarapoto|tumbes|moquegua|"
    r"ayacucho|huanuco|apurimac|abancay|pasco|madre\s+de\s+dios|amazonas|"
    r"huancavelica|moyobamba"
    r")\b"
)


def detect_modality(text: str) -> Modality:
    """Detecta modalidad a partir de texto libre (heurística compartida por todos los adapters)."""
    lower = text.lower()
    if any(k in lower for k in ("híbrido", "hibrido", "híbrida", "hibrida", "semipresencial", "presencial y remoto")):
        return Modality.HIBRIDO
    if any(k in lower for k in ("remoto", "home office", "teletrabajo", "100% virtual")):
        return Modality.REMOTO
    if "presencial" in lower:
        return Modality.PRESENCIAL
    return Modality.DESCONOCIDO


def is_lima_or_remote_location(
    location: Optional[str],
    modality: Optional[Modality] = None,
    title: Optional[str] = None,
) -> bool:
    """Retorna True si la oferta es Remoto o pertenece a Lima/Callao; descarta provincias presenciales."""
    from domain.normalization import _find_district_in_text, normalize_text

    if modality == Modality.REMOTO:
        return True

    norm_loc = normalize_text(location)
    norm_title = normalize_text(title)
    if any(k in norm_loc or k in norm_title for k in ("remoto", "teletrabajo", "home office")):
        return True

    if "lima" in norm_loc or "callao" in norm_loc:
        return True

    if _find_district_in_text(norm_loc, allow_acronyms=False):
        return True

    if NON_LIMA_REGIONS_RE.search(norm_loc):
        return False

    generic_loc = (
        not norm_loc
        or norm_loc in {"peru", "no especificado"}
        or not any(ch.isalpha() for ch in norm_loc)
    )
    if generic_loc and NON_LIMA_REGIONS_RE.search(norm_title):
        return False

    return True


def parse_relative_es_date(text: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """Convierte etiquetas relativas ('Hoy', 'Ayer', 'Hace 2 días', 'Hace 4 horas') a YYYY-MM-DD."""
    if not text:
        return None
    cleaned = " ".join(str(text).split()).strip().lower()
    if not cleaned:
        return None

    iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", cleaned)
    if iso_match:
        return iso_match.group(1)

    ref = now or datetime.now(_PERU_TZ)
    if "hoy" in cleaned or "recien" in cleaned or "recién" in cleaned or "minuto" in cleaned or "hora" in cleaned:
        return ref.strftime("%Y-%m-%d")
    if "ayer" in cleaned:
        return (ref - timedelta(days=1)).strftime("%Y-%m-%d")

    days_match = re.search(r"hace\s+(?:\+\s*)?(\d+)\s+d[ií]a", cleaned)
    if days_match:
        days = int(days_match.group(1))
        return (ref - timedelta(days=days)).strftime("%Y-%m-%d")

    weeks_match = re.search(r"hace\s+(?:\+\s*)?(\d+)\s+semana", cleaned)
    if weeks_match:
        weeks = int(weeks_match.group(1))
        return (ref - timedelta(days=weeks * 7)).strftime("%Y-%m-%d")

    return None


def extract_json_ld_date_posted(html: Optional[str]) -> Optional[str]:
    """Extrae la fecha YYYY-MM-DD del campo JSON-LD datePosted si está presente en el HTML."""
    if not html:
        return None
    match = re.search(r'"datePosted"\s*:\s*"(\d{4}-\d{2}-\d{2})', html, re.IGNORECASE)
    return match.group(1) if match else None


def is_within_max_age_days(date_str: Optional[str], max_days: int = 21, now: Optional[datetime] = None) -> bool:
    """Retorna True si date_str está dentro de max_days o si no es parseable."""
    if not date_str:
        return True
    ref = (now or datetime.now(_PERU_TZ)).replace(tzinfo=None)
    raw = str(date_str).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return (ref - dt).days <= max_days
        except ValueError:
            continue
    return True


def should_skip_candidate_title(title: Optional[str]) -> bool:
    """
    Pre-filtro ligero sobre el título en páginas de búsqueda para no desperdiciar
    cupos ni peticiones HTTP en puestos para egresados, senior o carreras ajenas.
    Mantiene títulos genéricos ('Practicante Pre Profesional') para evaluarlos por descripción.
    """
    from domain.normalization import (
        EXPLICIT_NON_IT_CAREER_RE,
        FALSE_SYSTEMS_PHRASES_RE,
        GENAI_MEDIA_MARKETING_RE,
        SENIOR_MANAGEMENT_TITLE_RE,
        STRONG_TECH_TITLE_RE,
        extract_role_level,
        normalize_text,
    )

    raw_norm = normalize_text(title)
    if not raw_norm:
        return True

    title_norm = FALSE_SYSTEMS_PHRASES_RE.sub(" ", raw_norm)

    if not _INTERNSHIP_MARKER_RE.search(title_norm):
        return True

    role_level = extract_role_level(title, "")
    if role_level in ("profesional", "trainee_junior"):
        return True

    if SENIOR_MANAGEMENT_TITLE_RE.search(title_norm):
        return True

    if GENAI_MEDIA_MARKETING_RE.search(title_norm) and not re.search(
        r"\b(ing(?:enieria)?\s+(?:de\s+)?sistemas|ing(?:enieria)?\s+(?:de\s+)?software|desarrollo\s+de\s+software|programacion|sql)\b",
        title_norm,
    ):
        return True

    has_tech_title = bool(
        STRONG_TECH_TITLE_RE.search(title_norm)
        or re.search(
            r"\b(sistemas|software|datos|data|bi|power\s+bi|inteligencia\s+artificial|rpa|ti|it)\b",
            title_norm,
        )
    )
    if has_tech_title:
        return False

    if EXPLICIT_NON_IT_CAREER_RE.search(raw_norm) or _NON_IT_PRACTICE_TITLE_RE.search(raw_norm):
        return True

    return False


class BaseJobAdapter(ABC):
    """
    Contrato base (Patrón Adapter) para fuentes de empleo.
    Permite desacoplar la extracción de datos de la lógica de negocio y persistencia.
    """
    #: Pausa entre peticiones al mismo sitio (scraping cortés)
    request_delay: float = 0.6
    retry_delays: tuple[float, ...] = (1.5, 3.0)
    max_consecutive_rate_limits: int | None = None
    max_runtime_seconds: float = 210.0

    def __init__(self, name: str):
        self.name = name
        self._consecutive_rate_limits: int = 0
        self.default_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "es-PE,es;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8"
        }

    def _reset_rate_limit_state(self) -> None:
        self._consecutive_rate_limits = 0

    def _is_rate_limited(self) -> bool:
        return (
            self.max_consecutive_rate_limits is not None
            and self._consecutive_rate_limits >= self.max_consecutive_rate_limits
        )

    def _budget_exceeded(self, start_ts: float, budget_seconds: float | None = None) -> bool:
        budget = self.max_runtime_seconds if budget_seconds is None else budget_seconds
        return (time.monotonic() - start_ts) >= budget

    def _client(self) -> httpx.Client:
        return httpx.Client(headers=self.default_headers, timeout=15.0, follow_redirects=True)

    def _get(self, client: httpx.Client, url: str, **kwargs) -> httpx.Response | None:
        """GET con pausa cortés y reintentos ante errores transitorios (429/5xx/red)."""
        if self._is_rate_limited():
            return None

        transient_codes = {429, 500, 502, 503, 504}
        max_attempts = len(self.retry_delays) + 1
        for attempt in range(max_attempts):
            try:
                time.sleep(self.request_delay)
                resp = client.get(url, **kwargs)
                if resp.status_code == 200:
                    self._consecutive_rate_limits = 0
                    return resp
                if resp.status_code in transient_codes and attempt + 1 < max_attempts:
                    retry_after_raw = resp.headers.get("Retry-After")
                    wait_seconds = self.retry_delays[attempt]
                    if retry_after_raw and retry_after_raw.strip().isdigit():
                        wait_seconds = min(5.0, max(1.0, float(retry_after_raw.strip())))
                    logger.warning(
                        f"[{self.name}] HTTP {resp.status_code} en {url}, reintentando en {wait_seconds:.0f}s..."
                    )
                    time.sleep(wait_seconds)
                    continue
                if resp.status_code == 429:
                    self._consecutive_rate_limits += 1
                    logger.warning(f"[{self.name}] HTTP 429 en {url}")
                    if self._is_rate_limited():
                        logger.warning(
                            f"[{self.name}] Límite de {self.max_consecutive_rate_limits} errores 429 "
                            "consecutivos alcanzado; omitiendo peticiones restantes."
                        )
                    return None
                logger.warning(f"[{self.name}] HTTP {resp.status_code} en {url}")
                return None
            except httpx.HTTPError as e:
                if attempt + 1 < max_attempts:
                    wait_seconds = self.retry_delays[attempt]
                    logger.warning(
                        f"[{self.name}] Error de red en {url} ({e}), reintentando en {wait_seconds:.0f}s..."
                    )
                    time.sleep(wait_seconds)
                    continue
                logger.warning(f"[{self.name}] Error de red en {url}: {e}")
                return None
        return None

    @abstractmethod
    def fetch_listings(self, limit: int = 15, known_urls: set[str] | None = None) -> List[JobListing]:
        """
        Extrae y normaliza las ofertas de la plataforma a modelos JobListing.
        Debe manejar sus propias excepciones de red y retornar una lista vacía o parcial en caso de error.
        """
        pass
