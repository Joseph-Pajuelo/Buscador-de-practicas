"""
Repositorio PostgreSQL en la nube vía Supabase HTTPS (PostgREST API).
Garantiza compatibilidad IPv4/IPv6 desde GitHub Actions y aislamiento multiusuario con RLS.
"""
import os
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Tuple, Set, Dict, Any, Callable

import httpx

from domain.models import JobListing, JobEvaluation
from domain.enums import JobSource, Modality
from storage.base import JobRepository, normalize_listing_enrichment

logger = logging.getLogger(__name__)


class SupabaseRepository(JobRepository):
    """
    Implementación de JobRepository conectada a Supabase Cloud mediante `service_role`.
    """

    RETRY_DELAYS: Tuple[float, ...] = (2.0, 4.0, 8.0)

    def __init__(
        self,
        url: Optional[str] = None,
        service_role_key: Optional[str] = None,
        client: Any = None,
    ):
        if client is not None:
            self.client = client
        else:
            self.url = (url or os.environ.get("SUPABASE_URL") or "").strip()
            self.service_role_key = (
                service_role_key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
            ).strip()
            if not self.url or not self.service_role_key:
                raise ValueError(
                    "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required to initialize SupabaseRepository"
                )
            from supabase import create_client
            self.client = create_client(self.url, self.service_role_key)

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        if isinstance(exc, (httpx.HTTPError, TimeoutError, ConnectionError, OSError)):
            return True
        code = str(getattr(exc, "code", "") or "").strip()
        if code in {"408", "429", "500", "502", "503", "504", "520", "521", "522", "523", "524"}:
            return True
        msg = str(exc).lower()
        return any(
            marker in msg
            for marker in (
                "status 408",
                "status 429",
                "status 500",
                "status 502",
                "status 503",
                "status 504",
                "status 520",
                "status 521",
                "status 522",
                "status 523",
                "status 524",
                "connection timed out",
                "timed out",
                "temporarily unavailable",
                "bad gateway",
                "service unavailable",
                "gateway timeout",
                "cloudflare",
            )
        )

    def _execute_with_retry(self, fn: Callable[[], Any], operation: str) -> Any:
        delays = self.RETRY_DELAYS
        for attempt in range(len(delays) + 1):
            try:
                return fn()
            except Exception as exc:
                if attempt < len(delays) and self._is_transient_error(exc):
                    delay = delays[attempt]
                    logger.warning(
                        f"[Supabase] Error transitorio en {operation} ({type(exc).__name__}), "
                        f"reintentando en {delay:.0f}s (intento {attempt + 1}/{len(delays)})..."
                    )
                    time.sleep(delay)
                    continue
                raise

    def _fetch_all_paginated(
        self,
        build_query: Callable[[], Any],
        operation: str,
        page_size: int = 1000,
    ) -> List[Dict[str, Any]]:
        all_rows: List[Dict[str, Any]] = []
        offset = 0
        while True:
            def _run(cur_offset: int = offset):
                query = build_query()
                if hasattr(query, "range"):
                    query = query.range(cur_offset, cur_offset + page_size - 1)
                return query, query.execute()

            query, resp = self._execute_with_retry(_run, f"{operation}[offset={offset}]")
            rows = resp.data or []
            all_rows.extend(rows)
            if not hasattr(query, "range") or len(rows) < page_size:
                break
            offset += page_size
        return all_rows

    # ========================================================================
    # 1. Deduplicación de URLs y Almacenamiento Enriquecido de Vacantes
    # ========================================================================
    def get_known_urls(self) -> Set[str]:
        """Obtiene todas las URLs registradas en job_listings paginando más allá del límite de 1,000 filas."""
        urls: Set[str] = set()
        try:
            rows = self._fetch_all_paginated(
                lambda: self.client.table("job_listings").select("url"),
                "get_known_urls",
            )
            for row in rows:
                if row.get("url"):
                    urls.add(row["url"])
            return urls
        except Exception as e:
            logger.error(f"Error fetching known URLs from Supabase: {e}")
            return urls

    def insert_listing(self, listing: JobListing) -> Tuple[Optional[int], bool]:
        """
        Inserta una vacante nueva con metadatos de Lima y empleador precomputados.
        Si el hash SHA-256 ya existe, conserva su estado actual sin reiniciarla a PENDING_EVALUATION.
        Retorna (id, is_new).
        """
        if not listing.deduplication_hash:
            listing.compute_hash()

        enrichment = normalize_listing_enrichment(listing)
        pub_date = enrichment["published_date"] or datetime.now(
            timezone(timedelta(hours=-5))
        ).strftime("%Y-%m-%d")

        payload = {
            "deduplication_hash": listing.deduplication_hash,
            "source": listing.source.value if hasattr(listing.source, "value") else str(listing.source),
            "title": listing.title,
            "company": listing.company,
            "location": listing.location,
            "modality": listing.modality.value if hasattr(listing.modality, "value") else str(listing.modality),
            "url": listing.url,
            "salary": listing.salary,
            "raw_description": listing.raw_description,
            "published_at": listing.published_at,
            "published_date": pub_date,
            "company_logo_url": listing.company_logo_url,
            "resolved_brand_key": enrichment["resolved_brand_key"],
            "resolved_via_agency": bool(enrichment["resolved_via_agency"]),
            "agency_clue": enrichment["agency_clue"] or "",
            "sector_hint": enrichment["sector_hint"],
            "district": enrichment["district"],
            "lima_zone": enrichment["lima_zone"],
            "category": enrichment["category"],
            "role_level": enrichment["role_level"],
            "english_required": enrichment["english_required"],
            "english_level": enrichment["english_level"],
            "salary_min": enrichment["salary_min"],
            "salary_max": enrichment["salary_max"],
            "status": "PENDING_EVALUATION",
        }

        # Verificar existencia previa por deduplication_hash para no sobreescribir el status EVALUATED
        existing = self._execute_with_retry(
            lambda: (
                self.client.table("job_listings")
                .select("id")
                .eq("deduplication_hash", listing.deduplication_hash)
                .execute()
            ),
            "insert_listing.select_existing",
        )
        if existing.data and len(existing.data) > 0:
            return existing.data[0]["id"], False

        resp = self._execute_with_retry(
            lambda: (
                self.client.table("job_listings")
                .upsert(payload, on_conflict="deduplication_hash")
                .execute()
            ),
            "insert_listing.upsert",
        )
        row_id = resp.data[0]["id"] if (resp.data and len(resp.data) > 0) else None
        return row_id, True

    # ========================================================================
    # 2. Gestión de Evaluaciones de IA / Heurística
    # ========================================================================
    def insert_evaluation(
        self,
        listing_id: int,
        evaluation: JobEvaluation,
        profile_id: Optional[str] = None,
    ) -> None:
        """
        Inserta o actualiza la evaluación asociándola a `profile_id` (None para el catálogo compartido)
        y actualiza el estado de la vacante a EVALUATED.
        """
        eval_payload = {
            "listing_id": listing_id,
            "profile_id": profile_id,
            "is_pre_professional": bool(evaluation.is_pre_professional),
            "is_unrealistic_or_smoke": bool(evaluation.is_unrealistic_or_smoke),
            "technical_match_score": float(evaluation.technical_match_score),
            "modality_score": float(evaluation.modality_score),
            "location_score": float(evaluation.location_score),
            "final_ranking_score": float(evaluation.final_ranking_score),
            "matching_skills": evaluation.matching_skills or [],
            "missing_skills": evaluation.missing_skills or [],
            "verdict_summary": evaluation.verdict_summary,
            "reasoning_chain": evaluation.reasoning.model_dump() if evaluation.reasoning else None,
            "engine": evaluation.engine or "heuristic",
        }

        self._execute_with_retry(
            lambda: (
                self.client.table("job_evaluations")
                .upsert(eval_payload, on_conflict="listing_id,profile_id")
                .execute()
            ),
            "insert_evaluation.upsert",
        )
        self._execute_with_retry(
            lambda: (
                self.client.table("job_listings")
                .update({"status": "EVALUATED"})
                .eq("id", listing_id)
                .execute()
            ),
            "insert_evaluation.mark_evaluated",
        )

    def get_pending_listings(self, limit: int = 200) -> List[Tuple[int, JobListing]]:
        """Recupera las vacantes pendientes de evaluación más recientes."""
        resp = self._execute_with_retry(
            lambda: (
                self.client.table("job_listings")
                .select("*")
                .eq("status", "PENDING_EVALUATION")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            ),
            "get_pending_listings",
        )
        results = []
        for row in resp.data or []:
            source_val = row.get("source")
            modality_val = row.get("modality")
            listing = JobListing(
                id=str(row["id"]),
                source=(
                    JobSource(source_val)
                    if source_val in JobSource._value2member_map_
                    else JobSource.PRACTICAS_PE
                ),
                title=row["title"],
                company=row["company"],
                location=row.get("location") or "Lima, Perú",
                modality=(
                    Modality(modality_val)
                    if modality_val in Modality._value2member_map_
                    else Modality.DESCONOCIDO
                ),
                url=row["url"],
                salary=row.get("salary"),
                raw_description=row["raw_description"],
                published_at=row.get("published_at"),
                company_logo_url=row.get("company_logo_url"),
                deduplication_hash=row["deduplication_hash"],
            )
            results.append((row["id"], listing))
        return results

    def reset_evaluations(self) -> None:
        """Limpia evaluaciones del catálogo base (profile_id IS NULL) y marca vacantes como pendientes."""
        self._execute_with_retry(
            lambda: self.client.table("job_evaluations").delete().is_("profile_id", "null").execute(),
            "reset_evaluations.delete",
        )
        self._execute_with_retry(
            lambda: self.client.table("job_listings").update({"status": "PENDING_EVALUATION"}).neq("id", 0).execute(),
            "reset_evaluations.mark_pending",
        )

    def get_all_evaluated_jobs(self) -> List[Dict[str, Any]]:
        """Recupera todas las vacantes evaluadas del catálogo base (profile_id IS NULL) ordenadas por puntaje."""
        rows = self._fetch_all_paginated(
            lambda: (
                self.client.table("job_evaluations")
                .select("*, job_listings(*)")
                .is_("profile_id", "null")
                .order("final_ranking_score", desc=True)
            ),
            "get_all_evaluated_jobs",
        )
        flat_results = []
        for row in rows:
            listing = row.get("job_listings") or {}
            combined = {
                "id": listing.get("id", row.get("listing_id")),
                "deduplication_hash": listing.get("deduplication_hash"),
                "title": listing.get("title", ""),
                "company": listing.get("company", ""),
                "location": listing.get("location", ""),
                "modality": listing.get("modality", ""),
                "url": listing.get("url", ""),
                "salary": listing.get("salary"),
                "source": listing.get("source", ""),
                "raw_description": listing.get("raw_description", ""),
                "published_at": listing.get("published_at"),
                "published_date": listing.get("published_date"),
                "created_at": listing.get("created_at"),
                "resolved_brand_key": listing.get("resolved_brand_key"),
                "resolved_via_agency": listing.get("resolved_via_agency", False),
                "agency_clue": listing.get("agency_clue", ""),
                "sector_hint": listing.get("sector_hint"),
                "is_pre_professional": row.get("is_pre_professional"),
                "is_unrealistic_or_smoke": row.get("is_unrealistic_or_smoke"),
                "technical_match_score": row.get("technical_match_score"),
                "modality_score": row.get("modality_score"),
                "location_score": row.get("location_score"),
                "final_ranking_score": row.get("final_ranking_score"),
                "matching_skills": row.get("matching_skills") or [],
                "missing_skills": row.get("missing_skills") or [],
                "verdict_summary": row.get("verdict_summary", ""),
                "evaluated_at": row.get("evaluated_at"),
                "reasoning_chain": row.get("reasoning_chain"),
                "engine": row.get("engine", "heuristic"),
            }
            flat_results.append(combined)
        return flat_results

    # ========================================================================
    # 3. Mantenimiento y Retención de Datos (Purga Segura > 21 Días)
    # ========================================================================
    def purge_expired_listings(self, max_age_days: int = 21) -> int:
        """
        Elimina vacantes con antigüedad mayor a `max_age_days` preservando
        intactas aquellas que cualquier usuario haya guardado en `user_job_states`.
        """
        cutoff_date = (
            datetime.now(timezone(timedelta(hours=-5))) - timedelta(days=max_age_days)
        ).strftime("%Y-%m-%d")
        try:
            states_rows = self._fetch_all_paginated(
                lambda: self.client.table("user_job_states").select("listing_id"),
                "purge_expired_listings.user_job_states",
            )
            protected_ids = {
                row["listing_id"]
                for row in states_rows
                if row.get("listing_id") is not None
            }

            listings_rows = self._fetch_all_paginated(
                lambda: self.client.table("job_listings").select("id, published_date, created_at"),
                "purge_expired_listings.job_listings",
            )
            expired_ids = []
            for row in listings_rows:
                row_id = row.get("id")
                if row_id is None or row_id in protected_ids:
                    continue
                pub = str(row.get("published_date") or "").strip()[:10]
                created = str(row.get("created_at") or "").strip()[:10]
                effective_date = pub or created
                if effective_date and effective_date < cutoff_date:
                    expired_ids.append(row_id)

            for i in range(0, len(expired_ids), 200):
                batch = expired_ids[i : i + 200]
                self._execute_with_retry(
                    lambda b=batch: self.client.table("job_listings").delete().in_("id", b).execute(),
                    f"purge_expired_listings.delete_batch_{i}",
                )

            logger.info(
                f"Purga de vacantes >{max_age_days} días (<{cutoff_date}): {len(expired_ids)} eliminadas."
            )
            return len(expired_ids)
        except Exception as e:
            logger.error(f"Error purging expired listings from Supabase: {e}")
            return 0

    def checkpoint(self) -> None:
        """No-op en Supabase: las peticiones HTTP PostgREST son atómicas."""
        pass
