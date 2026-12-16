#!/usr/bin/env python
"""
Orquestador Principal del Pipeline de Ingesta, Normalización y Evaluación con IA.

Flujo de ejecución en 3 etapas:
1. Extracción multi-portal (5 adapters), filtro determinista de relevancia TI/Sistemas
   y deduplicación criptográfica SHA-256.
2. Evaluación híbrida mediante grafo LangGraph (pre-filtro 0 tokens + Gemini 4 Hydrogen CoT
   con Circuit Breaker y degradación elegante a motor heurístico).
3. Consolidación de métricas de recomendación y purga de vacantes expiradas (> 21 días)
   protegiendo aquellas que tienen seguimiento activo en el CRM de usuarios.
"""

import os
import sys
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional, Callable

# ============================================================================
# 1. Configuración de Entorno y Rutas de Importación
# ============================================================================
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

pipeline_root = Path(__file__).resolve().parent
repo_root = pipeline_root.parent.parent

for p in (repo_root, pipeline_root):
    p_str = str(p)
    if p_str in sys.path:
        sys.path.remove(p_str)
    sys.path.insert(0, p_str)

from config.candidate_profile import CANDIDATE_PROFILE
from storage.base import JobRepository
from storage.sqlite_repo import SqliteRepository
from storage.supabase_repo import SupabaseRepository
from adapters.practicas_pe import PracticasPeAdapter
from adapters.bumeran import BumeranAdapter
from adapters.linkedin import LinkedInGuestAdapter
from adapters.computrabajo import ComputrabajoAdapter
from adapters.cvmatcher import CVMatcherAdapter
from ai.matcher import JobMatcherAI
from domain.ranking import sort_by_modality_then_score, is_recommended
from domain.normalization import classify_systems_software_relevance

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("JobHunterPipeline")


# ============================================================================
# 2. Factorías de Repositorio y Conectores de Portales (Adapters)
# ============================================================================
def get_repository(backend: str = "auto") -> JobRepository:
    """Resuelve la implementación de JobRepository según el parámetro o variables de entorno."""
    selected = backend.lower().strip()
    if selected == "auto":
        if os.environ.get("SUPABASE_URL", "").strip() and os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip():
            selected = "supabase"
        else:
            selected = "sqlite"

    if selected == "supabase":
        logger.info("Usando backend de persistencia Supabase (PostgREST HTTPS)")
        return SupabaseRepository()
    elif selected == "sqlite":
        logger.info("Usando backend de persistencia SQLite local")
        return SqliteRepository()
    else:
        raise ValueError(
            f"Backend de persistencia desconocido: {backend}. Use 'auto', 'supabase' o 'sqlite'."
        )


def get_adapters():
    """Retorna los 5 adaptadores activos para portales de empleo en Perú."""
    return [
        PracticasPeAdapter(),
        BumeranAdapter(),
        LinkedInGuestAdapter(),
        ComputrabajoAdapter(),
        CVMatcherAdapter(),
    ]


# ============================================================================
# 3. Ejecución del Pipeline Principal
# ============================================================================
def run_pipeline(
    limit_per_source: int = 40,
    min_score: float = 50.0,
    selected_adapters: Optional[List[str]] = None,
    reevaluate_all: bool = False,
    backend: str = "auto",
    repo: Optional[JobRepository] = None,
    on_progress: Optional[Callable[[str, float], None]] = None,
) -> dict:
    pipeline_start = time.monotonic()
    logger.info("=== INICIANDO PIPELINE DE CAZADOR DE VACANTES (5 FUENTES) ===")
    db = repo or get_repository(backend=backend)

    if reevaluate_all:
        logger.info("Reseteando evaluaciones previas para re-evaluar todo el catálogo...")
        db.reset_evaluations()

    adapters = [
        a for a in get_adapters()
        if selected_adapters is None or a.name in selected_adapters
    ]

    total_extracted = 0
    total_filtered_off_career = 0
    total_new = 0
    per_source_stats = {}
    known_urls = db.get_known_urls()

    # ------------------------------------------------------------------------
    # Etapa 1: Extracción en paralelo, filtro de carrera y deduplicación
    # ------------------------------------------------------------------------
    stage1_start = time.monotonic()
    known_urls_snapshot = set(known_urls)

    def _fetch_adapter(adapter):
        adapter_start = time.monotonic()
        logger.info(f"Ejecutando adapter: {adapter.name} (límite={limit_per_source})...")
        try:
            listings = adapter.fetch_listings(
                limit=limit_per_source,
                known_urls=set(known_urls_snapshot),
            )
            elapsed = time.monotonic() - adapter_start
            logger.info(
                f"[{adapter.name}] Extracción completada en {elapsed:.1f}s ({len(listings)} vacantes)"
            )
            return listings
        except Exception:
            elapsed = time.monotonic() - adapter_start
            logger.exception(f"[{adapter.name}] Fallo inesperado en extracción tras {elapsed:.1f}s")
            return []

    if on_progress:
        on_progress(f"Escaneando {len(adapters)} portales en paralelo...", 0.1)

    if len(adapters) > 1:
        with ThreadPoolExecutor(max_workers=len(adapters), thread_name_prefix="adapter") as pool:
            extracted_by_adapter = list(pool.map(_fetch_adapter, adapters))
    elif len(adapters) == 1:
        extracted_by_adapter = [_fetch_adapter(adapters[0])]
    else:
        extracted_by_adapter = []

    for idx, (adapter, listings) in enumerate(zip(adapters, extracted_by_adapter)):
        if on_progress:
            on_progress(
                f"Procesando {adapter.name} ({idx + 1}/{len(adapters)})...",
                (idx + 1) / max(len(adapters) + 1, 1),
            )
        total_extracted += len(listings)
        new_in_source = 0
        filtered_out_in_source = 0

        for item in listings:
            source_val = item.source.value if hasattr(item.source, "value") else str(item.source)
            is_relevant, reject_reason = classify_systems_software_relevance(
                item.title,
                item.raw_description,
                source_val,
            )
            if not is_relevant:
                filtered_out_in_source += 1
                total_filtered_off_career += 1
                logger.debug(
                    f"[FILTRADA - {adapter.name}] ({reject_reason}) {item.title} @ {item.company}"
                )
                continue

            _, is_new = db.insert_listing(item)
            if is_new:
                total_new += 1
                new_in_source += 1
                logger.info(
                    f"[NUEVA - {adapter.name}] {item.title} @ {item.company} ({item.modality.value})"
                )

        per_source_stats[adapter.name] = {
            "extracted": len(listings),
            "filtered_off_career": filtered_out_in_source,
            "new": new_in_source,
        }

    stage1_elapsed = time.monotonic() - stage1_start
    logger.info(
        f"Extracción finalizada en {stage1_elapsed:.1f}s. Extraídas: {total_extracted} | "
        f"Filtradas fuera de Sistemas/Software: {total_filtered_off_career} | "
        f"Nuevas únicas: {total_new}"
    )

    # ------------------------------------------------------------------------
    # Etapa 2: Evaluación Híbrida (Pre-filtro + Gemini 4 Hydrogen con Circuit Breaker)
    # ------------------------------------------------------------------------
    stage2_start = time.monotonic()
    matcher = JobMatcherAI()
    pending_jobs = db.get_pending_listings(limit=400)
    if on_progress:
        on_progress(f"Evaluando {len(pending_jobs)} vacantes pendientes...", 0.85)

    for listing_id, listing in pending_jobs:
        evaluation = matcher.evaluate(listing, CANDIDATE_PROFILE)
        db.insert_evaluation(listing_id, evaluation)
        logger.info(
            f"-> {evaluation.final_ranking_score}/100 | PreProf={evaluation.is_pre_professional} | "
            f"{listing.title} ({listing.company}) [{listing.source.value}]"
        )

    stage2_elapsed = time.monotonic() - stage2_start
    logger.info(
        f"Evaluación finalizada en {stage2_elapsed:.1f}s ({len(pending_jobs)} vacantes)."
    )

    # ------------------------------------------------------------------------
    # Etapa 3: Consolidación de Ranking y Purga de Vacantes Expiradas (> 21 días)
    # ------------------------------------------------------------------------
    evaluated_jobs = db.get_all_evaluated_jobs()
    recommended = sort_by_modality_then_score(
        [j for j in evaluated_jobs if is_recommended(j, min_score)]
    )

    if hasattr(db, "purge_expired_listings"):
        db.purge_expired_listings(max_age_days=21)
    db.checkpoint()

    total_elapsed = time.monotonic() - pipeline_start
    logger.info(f"=== PIPELINE COMPLETADO EN {total_elapsed:.1f}s ===")

    if on_progress:
        on_progress("¡Proceso completado!", 1.0)

    engine_label = (
        f"Gemini ({matcher.MODEL_ID})"
        if (matcher.client and not matcher._circuit_open)
        else "Heurístico + Circuit Breaker"
    )
    return {
        "extracted": total_extracted,
        "filtered_off_career": total_filtered_off_career,
        "new": total_new,
        "evaluated": len(pending_jobs),
        "recommended": len(recommended),
        "per_source": per_source_stats,
        "ai_engine": engine_label,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Chapa tu práctica — Pipeline de Ingesta y Evaluación")
    parser.add_argument("--limit", type=int, default=40, help="Límite de vacantes por portal")
    parser.add_argument("--min-score", type=float, default=50.0, help="Puntaje mínimo recomendado")
    parser.add_argument(
        "--reevaluate-all",
        action="store_true",
        help="Re-evaluar todas las vacantes del catálogo",
    )
    parser.add_argument(
        "--backend",
        type=str,
        default="auto",
        choices=["auto", "supabase", "sqlite"],
        help="Backend de persistencia: auto (Supabase si hay env vars, si no SQLite), supabase, sqlite",
    )
    args = parser.parse_args()

    summary = run_pipeline(
        limit_per_source=args.limit,
        min_score=args.min_score,
        reevaluate_all=args.reevaluate_all,
        backend=args.backend,
    )
    print("\n" + "=" * 75)
    for k, v in summary.items():
        print(f"  {k:20}: {v}")
    print("=" * 75)
