import os
import json
import logging
import re
import time
from pathlib import Path
from typing import Dict, Any, List
from dotenv import load_dotenv

from domain.models import JobListing, JobEvaluation, LLMJobAssessment, ReasoningChain
from domain.enums import Modality
from .prompts import SYSTEM_EVALUATION_PROMPT, build_matching_prompt

logger = logging.getLogger(__name__)

# ============================================================================
# 1. Configuración de Entorno, Timeouts y Pool de Concurrencia
# ============================================================================
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

# Un razonamiento Chain-of-Thought completo requiere un margen de tiempo controlado.
LLM_TIMEOUT_SECONDS = 18.0


def resolve_gemini_api_key(explicit_key: str | None = None) -> str | None:
    """
    Resuelve la GEMINI_API_KEY con prioridad:
    1. Clave explícita pasada por parámetro.
    2. Variables de entorno del sistema o archivo local .env.
    """
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)

    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    return env_key or None


# ============================================================================
# 2. Motor de Evaluación Semántica y Matching con IA (JobMatcherAI)
# ============================================================================
class JobMatcherAI:
    """
    Motor híbrido de evaluación de vacantes:
    1. Pre-filtrado heurístico (0 tokens para puestos de egresados/seniors u ofertas trampa).
    2. Inferencia estructurada con Google Gemini API (gemini-4-hydrogen + Pydantic JSON Schema).
    3. Patrón Circuit Breaker: reintenta errores transitorios antes de contar fallos consecutivos;
       tras CIRCUIT_BREAKER_THRESHOLD fallos seguidos (o un error fatal de API key/modelo),
       degrada el resto del lote al motor heurístico sin detener el pipeline.
    """
    MODEL_ID = "gemini-4-hydrogen"
    LLM_MIN_CALL_INTERVAL_SECONDS = 0.4
    LLM_RETRY_DELAYS = (2.0,)
    CIRCUIT_BREAKER_THRESHOLD = 3

    def __init__(self, api_key: str | None = None):
        self.api_key = resolve_gemini_api_key(api_key)
        self.client = None
        self._circuit_open = False
        self._consecutive_failures = 0
        self._last_llm_call_ts = 0.0
        if self.api_key:
            try:
                from google import genai
                self.client = genai.Client(
                    api_key=self.api_key,
                    http_options={
                        "timeout": int(LLM_TIMEOUT_SECONDS * 1000),
                        "retry_options": {"attempts": 1},
                    },
                )
                logger.info(f"Cliente Gemini ({self.MODEL_ID}) inicializado exitosamente.")
            except Exception as e:
                logger.warning(f"No se pudo inicializar Gemini SDK: {e}. Se usará motor heurístico.")

    @property
    def llm_available(self) -> bool:
        return bool(self.client) and not self._circuit_open

    @staticmethod
    def _is_fatal_llm_error(exc: Exception) -> bool:
        code = str(getattr(exc, "code", "") or "").lower()
        msg = f"{code} {str(exc).lower()}"
        return any(
            marker in msg
            for marker in (
                "401",
                "403",
                "404",
                "api_key_invalid",
                "api key not valid",
                "permission_denied",
                "invalid api key",
                "model not found",
            )
        )

    @staticmethod
    def _is_timeout_error(exc: Exception) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        msg = f"{type(exc).__name__} {exc}".lower()
        return any(marker in msg for marker in ("timeout", "timed out", "deadline_exceeded"))

    @staticmethod
    def _is_transient_llm_error(exc: Exception) -> bool:
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True
        code = str(getattr(exc, "code", "") or "").lower()
        msg = f"{code} {str(exc).lower()}"
        return any(
            marker in msg
            for marker in (
                "408",
                "429",
                "500",
                "502",
                "503",
                "504",
                "resource_exhausted",
                "rate limit",
                "unavailable",
                "deadline_exceeded",
                "overloaded",
                "timeout",
                "timed out",
            )
        )

    def open_circuit(self, reason: str):
        """Abre el Circuit Breaker ante fallos de red/cuota para degradar al motor heurístico."""
        if not self._circuit_open:
            logger.warning(
                f"Circuit Breaker abierto ({reason}). El resto del lote usará el motor heurístico."
            )
        self._circuit_open = True

    def record_llm_success(self) -> None:
        self._consecutive_failures = 0

    def record_llm_failure(self, exc: Exception) -> None:
        detail = f"{type(exc).__name__}: {str(exc)[:240]}"
        if self._is_fatal_llm_error(exc):
            logger.warning(f"[Gemini] Error fatal en evaluación LLM: {detail}")
            self.open_circuit(detail)
            return

        self._consecutive_failures += 1
        logger.warning(
            f"[Gemini] Fallo LLM ({self._consecutive_failures}/{self.CIRCUIT_BREAKER_THRESHOLD}): {detail}"
        )
        if self._consecutive_failures >= self.CIRCUIT_BREAKER_THRESHOLD:
            self.open_circuit(detail)

    def evaluate(self, listing: JobListing, candidate_profile: Dict[str, Any]) -> JobEvaluation:
        """
        Punto de entrada único. Delega en el grafo LangGraph (ai/graph.py):
        pre-filtro determinista -> razonamiento CoT con Gemini -> puntaje determinista,
        con Circuit Breaker y degradación elegante al motor heurístico.
        """
        from .graph import evaluate_with_graph
        return evaluate_with_graph(self, listing, candidate_profile)

    def assess_with_gemini(self, listing: JobListing, candidate_profile: Dict[str, Any]) -> LLMJobAssessment:
        """Llama a Gemini con salida estructurada (CoT primero), pacing cortés y reintentos transitorios."""
        json_retries_used = 0
        max_attempts = len(self.LLM_RETRY_DELAYS) + 1
        for attempt in range(max_attempts):
            elapsed = time.monotonic() - self._last_llm_call_ts
            if self._last_llm_call_ts > 0 and elapsed < self.LLM_MIN_CALL_INTERVAL_SECONDS:
                time.sleep(self.LLM_MIN_CALL_INTERVAL_SECONDS - elapsed)
            self._last_llm_call_ts = time.monotonic()

            attempt_start = time.monotonic()
            try:
                return self._call_gemini(listing, candidate_profile)
            except Exception as exc:
                if self._is_fatal_llm_error(exc):
                    raise
                if self._is_timeout_error(exc) and (time.monotonic() - attempt_start) >= LLM_TIMEOUT_SECONDS * 0.8:
                    raise
                is_json_err = isinstance(exc, ValueError) and not self._is_transient_llm_error(exc)
                if is_json_err:
                    if json_retries_used < 1 and attempt + 1 < max_attempts:
                        json_retries_used += 1
                        logger.warning(f"[Gemini] Salida JSON inválida, reintentando ({attempt + 1})...")
                        time.sleep(self.LLM_RETRY_DELAYS[attempt])
                        continue
                    raise
                if self._is_transient_llm_error(exc) and attempt + 1 < max_attempts:
                    delay = self.LLM_RETRY_DELAYS[attempt]
                    logger.warning(
                        f"[Gemini] Error transitorio ({type(exc).__name__}), reintentando en {delay:.0f}s..."
                    )
                    time.sleep(delay)
                    continue
                raise

        raise RuntimeError("Unreachable Gemini retry state")

    def _call_gemini(self, listing: JobListing, candidate_profile: Dict[str, Any]) -> LLMJobAssessment:
        prompt = build_matching_prompt(
            candidate_profile_json=json.dumps(candidate_profile, ensure_ascii=False, indent=2),
            job_listing_dict=listing.model_dump(mode="json"),
        )
        interaction = self.client.interactions.create(
            model=self.MODEL_ID,
            input=prompt,
            system_instruction=SYSTEM_EVALUATION_PROMPT,
            generation_config={"thinking_level": "low"},
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": LLMJobAssessment.model_json_schema(),
            },
            timeout=LLM_TIMEOUT_SECONDS,
            store=False,
        )
        if not interaction.output_text:
            raise ValueError("Gemini returned empty output_text")
        return LLMJobAssessment.model_validate_json(interaction.output_text)

    # ========================================================================
    # 3. Ponderación Determinista de Modalidad, Ubicación y Ranking Final
    # ========================================================================
    def apply_deterministic_scores(self, evaluation: JobEvaluation, listing: JobListing) -> JobEvaluation:
        """Modalidad (25%), ubicación (20%) y ranking final (100 pts) se calculan por reglas fijas."""
        evaluation.modality_score = round(self._calculate_modality_score(listing.modality), 2)
        evaluation.location_score = round(
            self._calculate_location_score(listing.location, listing.raw_description), 2
        )
        evaluation.final_ranking_score = round(
            (
                evaluation.technical_match_score * 0.55
                + evaluation.modality_score * 0.25
                + evaluation.location_score * 0.20
            )
            * 100.0,
            2,
        )
        return evaluation

    def _calculate_modality_score(self, modality: Modality) -> float:
        if modality == Modality.HIBRIDO:
            return 1.0   # Prioridad #1
        elif modality == Modality.PRESENCIAL:
            return 0.85  # Prioridad #2
        elif modality == Modality.REMOTO:
            return 0.70  # Prioridad #3
        return 0.55

    def _calculate_location_score(self, location: str, raw_desc: str) -> float:
        text = f"{location} {raw_desc}".lower()
        far_zones = [
            "huacho", "barranca", "cañete", "arequipa", "trujillo", "piura",
            "cusco", "chiclayo", "ica", "lurin", "lurín", "ventanilla", "ancón",
        ]
        if any(z in text for z in far_zones):
            return 0.25

        preferred = [
            "ate", "vitarte", "la molina", "molina", "surco", "san isidro",
            "san borja", "la victoria", "miraflores", "lince", "jesús maría",
            "jesus maria", "santa anita", "cercado de lima", "lima centro",
        ]
        if any(d in text for d in preferred):
            return 1.0
        if "lima" in text:
            return 0.80
        if "remoto" in text:
            return 0.70
        return 0.45

    # ========================================================================
    # 4. Motor Heurístico Determinista (Pre-filtro y Fallback sin LLM)
    # ========================================================================
    def _evaluate_heuristic(self, listing: JobListing, candidate_profile: Dict[str, Any]) -> JobEvaluation:
        desc_lower = listing.raw_description.lower()
        title_lower = listing.title.lower()
        combined = f"{title_lower} {desc_lower}"

        # 4.1 Validación rigurosa de Práctica Preprofesional (Estudiante vs Egresado/Empleo regular)
        is_pre = True
        reject_reason = ""

        has_pre_in_title = bool(re.search(r"\bpre\b|pre[\s\-]*profesional", title_lower))
        is_profesional_title = bool(
            re.search(
                r"\b(practicante[s]?\s+profesional(es)?|pr[áa]ctica[s]?\s+profesional(es)?|practicante\s+pro)\b",
                title_lower,
            )
        )
        has_egresado_title = bool(
            re.search(r"\b(egresad[oa]s?|bachiller(es)?|titulad[oa]s?|graduate|graduad[oa]s?)\b", title_lower)
        )

        has_student_marker = any(
            m in combined
            for m in [
                "preprofesional", "pre-profesional", "pre profesional",
                "7mo", "8vo", "9no", "séptimo", "septimo", "octavo", "noveno", "décimo", "decimo", "10mo",
                "estudiante universitario", "estudiantes universitarios",
                "estudiantes de", "estudiante de", "últimos ciclos", "ultimos ciclos",
                "cursando actualmente", "en curso",
            ]
        )

        # Regla A: Título explícito de práctica profesional o dirigido a egresados/graduados
        if is_profesional_title and not has_pre_in_title:
            is_pre = False
            reject_reason = "El título indica Práctica Profesional (exclusiva para egresados universitarios, no preprofesional)."
        elif has_egresado_title and not has_pre_in_title:
            is_pre = False
            reject_reason = "El puesto está dirigido a egresados/graduados (no para estudiante de 8vo ciclo)."

        # Regla B: Empleo regular que no es modalidad formativa de prácticas
        if is_pre:
            is_internship_title = any(
                k in title_lower
                for k in ["practicante", "práctica", "practica", "trainee", "becari", "pasant", "intern"]
            )
            has_student_in_desc = any(
                m in desc_lower
                for m in [
                    "preprofesional", "pre-profesional", "pre profesional",
                    "7mo", "8vo", "9no", "séptimo", "septimo", "octavo", "noveno",
                    "estudiante universitario", "estudiante de", "estudiantes de", "últimos ciclos",
                ]
            )
            if not is_internship_title and not has_pre_in_title and not has_student_in_desc:
                is_pre = False
                reject_reason = "Puesto laboral regular (no es convocatoria de práctica preprofesional formativa)."

        # Regla C: Modalidad explícita en ficha técnica / descripción
        if is_pre:
            mod_match = re.search(r"modalidad\s+de\s+pr[áa]cticas?:\s*([^\r\n]+)", desc_lower)
            if mod_match:
                mod_text = mod_match.group(1).strip()
                if "pre" not in mod_text and ("profesional" in mod_text or "profesionales" in mod_text):
                    is_pre = False
                    reject_reason = f"La convocatoria especifica 'Modalidad de prácticas: {mod_text}', incompatible con preprofesional."

        # Regla D: Requisito de egreso excluyente sin opción para estudiantes
        if is_pre:
            has_egresado_req = bool(
                re.search(
                    r"\b(constancia\s+de\s+egresad|acreditar\s+ser\s+egresad|condici[óo]n\s+de\s+egresad|"
                    r"egresad[oa]\s+universitari[oa]|egresad[oa]\s+de\s+(las\s+)?carreras?|"
                    r"egresado\s+o\s+bachiller|bachiller\s+o\s+titulado|titulado\s+colegiado|"
                    r"reci[eé]n\s+egresad[oa]|formaci[oó]n\s+universitaria\s+completa)\b",
                    desc_lower,
                )
            )
            if has_egresado_req and not has_student_marker and not has_pre_in_title:
                is_pre = False
                reject_reason = "Exige constancia de egreso, formación universitaria completa o condición de egresado/bachiller."

        # 4.2 Detección de ofertas trampa / humo (sin remuneración o experiencia senior)
        is_smoke = False
        if "ad honorem" in combined or "no remunerado" in combined or "sin remuneración" in combined:
            is_smoke = True
        if re.search(r"[2-5]\s*a[ñn]os\s+de\s+experiencia", desc_lower):
            is_smoke = True

        # 4.3 Match de Habilidades Técnicas y de Dominio
        key_skills_map = {
            "python": "Python",
            "sql": "SQL / Consultas Avanzadas",
            "power bi": "Power BI / Dashboards",
            "powerbi": "Power BI / Dashboards",
            "excel": "Microsoft Excel",
            "java": "Java 17",
            "spring": "Spring Boot",
            "react": "React / TypeScript",
            "typescript": "React / TypeScript",
            "langgraph": "Agentes IA / LangGraph",
            "agente": "Agentes Autónomos de IA",
            "inteligencia artificial": "Inteligencia Artificial",
            "automatizaci": "Automatización de Procesos",
            "datos": "Análisis y Modelado de Datos",
            "data": "Análisis y Modelado de Datos",
            "bi ": "Business Intelligence (BI)",
            "indicadores": "KPIs e Inteligencia Comercial",
            "kpi": "KPIs e Inteligencia Comercial",
            "auditor": "Auditorías y Control de Calidad",
            "postgresql": "PostgreSQL",
            "mongodb": "MongoDB",
            "sql server": "SQL Server",
            "git": "Git / GitHub",
            "api": "APIs REST",
        }

        matching: List[str] = []
        for term, label in key_skills_map.items():
            if term in combined and label not in matching:
                matching.append(label)

        common_extras = ["AWS", "Docker", "Azure", "GCP", "Spark", "Airflow", "SAP", "Tableau", "Inglés Avanzado"]
        missing: List[str] = [s for s in common_extras if s.lower() in desc_lower]

        title_bonus = (
            0.20
            if any(
                k in title_lower
                for k in [
                    "sistemas", "datos", "data", "ia", "inteligencia artificial",
                    "automatiz", "software", "ti", "tecnolog", "informátic", "informatic", "bi", "comercial",
                ]
            )
            else 0.0
        )
        base_match = min(1.0, round(0.30 + len(matching) * 0.11 + title_bonus, 2))
        if not matching and title_bonus == 0:
            base_match = 0.25

        modality_score = self._calculate_modality_score(listing.modality)
        loc_score = self._calculate_location_score(listing.location, listing.raw_description)
        final_score = round((base_match * 0.55 + modality_score * 0.25 + loc_score * 0.20) * 100.0, 2)

        skills_str = ", ".join(matching[:4]) if matching else "ninguna competencia clave explícita"

        from domain.normalization import extract_role_level

        detected_role_level = extract_role_level(listing.title, listing.raw_description)
        is_pre = detected_role_level == "preprofesional"
        if not is_pre and not reject_reason:
            reject_reason = (
                f"Nivel laboral detectado: {detected_role_level} "
                "(solo preprofesional es apto para estudiante de 8vo ciclo)."
            )

        status_note = (
            "Apta para 8vo ciclo (preprofesional)."
            if is_pre
            else f"Descartada: {reject_reason or 'No es preprofesional.'}"
        )
        verdict = (
            f"{status_note} Coincide en {len(matching)} competencias clave ({skills_str}). "
            f"Ubicación: {listing.location} · Modalidad: {listing.modality.value}."
        )

        # 4.4 Construcción de Cadena de Razonamiento Auditable
        if not is_pre:
            academic = (
                reject_reason
                or "La oferta apunta a egresados/bachilleres o empleo regular; incompatible con estudiante de 8vo ciclo."
            )
        elif has_student_marker or has_pre_in_title:
            academic = "La oferta menciona explícitamente prácticas preprofesionales o ciclo universitario compatible con el 8vo."
        else:
            academic = "Es una práctica, aunque no especifica ciclo; se asume compatible con un estudiante de 8vo ciclo."

        experience = (
            "Detecta exigencia de 2+ años de experiencia o falta de remuneración: posible oferta trampa."
            if is_smoke
            else "No se detectan exigencias de experiencia irreales ni señales de práctica no remunerada."
        )

        reasoning = ReasoningChain(
            academic_eligibility=academic,
            experience_requirements=experience,
            tech_stack_overlap=(
                f"Coincidencias detectadas por reglas: {', '.join(matching)}."
                if matching
                else "No se detectaron tecnologías del perfil en el texto de la oferta."
            ),
            gaps_and_risks=(
                f"Pide tecnologías que el perfil no cubre: {', '.join(missing)}."
                if missing
                else "No se detectan brechas tecnológicas relevantes en el texto."
            ),
            score_rationale=(
                f"Puntaje técnico {base_match:.2f} = base 0.30 + 0.11 por cada una de las {len(matching)} coincidencias"
                f"{' + 0.20 por título del área TI/datos' if title_bonus else ''} (motor heurístico, sin LLM)."
            ),
        )

        return JobEvaluation(
            reasoning=reasoning,
            engine="heuristic",
            is_pre_professional=is_pre,
            is_unrealistic_or_smoke=is_smoke,
            technical_match_score=base_match,
            modality_score=round(modality_score, 2),
            location_score=round(loc_score, 2),
            final_ranking_score=final_score,
            matching_skills=matching,
            missing_skills=missing,
            verdict_summary=verdict,
        )
