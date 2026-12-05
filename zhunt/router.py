"""Coordinator composing classification, registry selection, and stickiness."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from threading import RLock

from zhunt.brain import (
    Classification,
    ClassificationInput,
    HeuristicClassifier,
    SessionStickiness,
    Tier,
    session_key,
)
from zhunt.registry import ModelRegistry, RegistryError


class FailureKind(str, Enum):
    PROVIDER_ERROR = "provider-error"
    TRUNCATION = "truncation"
    REFUSAL = "refusal"


CASCADE_ENV = "ZHUNT_CASCADE"
CASCADE_COLD_PREFILL_ENV = "ZHUNT_CASCADE_COLD_PREFILL_TOKENS"
CASCADE_STRIKES_ENV = "ZHUNT_CASCADE_FAILURE_STRIKES"
DEFAULT_CASCADE_COLD_PREFILL_TOKENS = 24_000
DEFAULT_CASCADE_FAILURE_STRIKES = 2
_CASCADE_TRUTHY = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class CascadePolicy:
    """Opt-in hybrid local-first + single-turn free-cloud burst policy (Patch 0032).

    Disabled by default (``ZHUNT_CASCADE=1`` enables it). Never overrides
    ``request.local_only`` (``x-zhunt-private: 1`` or ``zhunt-local``/``zhunt-private``).
    """

    enabled: bool = False
    cold_prefill_tokens: int = DEFAULT_CASCADE_COLD_PREFILL_TOKENS
    failure_strikes_threshold: int = DEFAULT_CASCADE_FAILURE_STRIKES

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CascadePolicy:
        source = env or {}
        enabled = (source.get(CASCADE_ENV) or "").strip().lower() in _CASCADE_TRUTHY
        raw_tokens = (source.get(CASCADE_COLD_PREFILL_ENV) or "").strip()
        cold_prefill = (
            int(raw_tokens)
            if raw_tokens.isdigit() and int(raw_tokens) >= 1
            else DEFAULT_CASCADE_COLD_PREFILL_TOKENS
        )
        raw_strikes = (source.get(CASCADE_STRIKES_ENV) or "").strip()
        strikes = (
            int(raw_strikes)
            if raw_strikes.isdigit() and int(raw_strikes) >= 1
            else DEFAULT_CASCADE_FAILURE_STRIKES
        )
        return cls(
            enabled=enabled,
            cold_prefill_tokens=cold_prefill,
            failure_strikes_threshold=strikes,
        )


@dataclass(frozen=True)
class CascadeDecision:
    """Per-turn hybrid cascade outcome."""

    target: str  # "default" | "local" | "cloud"
    burst: bool = False
    reason: str = "disabled"
    local_strikes: int = 0


@dataclass(frozen=True)
class RoutingRequest:
    """Protocol-neutral request emitted by each wire adapter."""

    model_alias: str
    user_text: str
    first_user_message: str
    system_prompt: str = ""
    session_id: str | None = None
    estimated_input_tokens: int | None = None
    estimated_output_tokens: int = 1
    has_tool_calls: bool = False
    # A private chat: only a model on this computer may answer it.
    local_only: bool = False

    def classification_input(self) -> ClassificationInput:
        return ClassificationInput(
            user_text=self.user_text,
            system_prompt=self.system_prompt,
            estimated_tokens=self.estimated_input_tokens,
            has_tool_calls=self.has_tool_calls,
        )


@dataclass(frozen=True)
class RoutingDecision:
    session_key: str
    requested_alias: str
    tier: Tier
    model: str
    classification: Classification | None
    explicit_override: bool
    reused_session_route: bool
    escalation_count: int = 0
    failure: FailureKind | None = None


class RoutingCoordinator:
    """The shared routing contract used by all inbound dialects."""

    _CLEAN_TURNS_TO_DECAY = 3

    def __init__(
        self,
        *,
        registry: ModelRegistry,
        classifier: HeuristicClassifier | None = None,
        stickiness: SessionStickiness | None = None,
        latency_weight: float = 0.0,
        cascade_policy: CascadePolicy | None = None,
    ) -> None:
        self.registry = registry
        self.classifier = classifier or HeuristicClassifier()
        self.stickiness = stickiness or SessionStickiness()
        self.latency_weight = latency_weight
        self.cascade_policy = cascade_policy or CascadePolicy()
        self._failure_counts: dict[str, int] = {}
        self._local_failure_strikes: dict[str, int] = {}
        self._promoted_sessions: dict[str, int] = {}
        self._lock = RLock()

    def evaluate_cascade(
        self,
        request: RoutingRequest,
        key: str | None = None,
    ) -> CascadeDecision:
        """Evaluate whether a turn should stay local or burst to cloud for a single turn.

        Hard privacy invariant: ``request.local_only`` ALWAYS stays local regardless of
        cascade policy, token count, or consecutive failure strikes.
        """

        if request.local_only:
            return CascadeDecision(
                target="local",
                burst=False,
                reason="local_only_privacy",
                local_strikes=0,
            )
        if not self.cascade_policy.enabled:
            return CascadeDecision(
                target="default",
                burst=False,
                reason="disabled",
                local_strikes=0,
            )
        session = key or session_key(
            session_id=request.session_id,
            system_prompt=request.system_prompt,
            first_user_message=request.first_user_message,
        )
        strikes = self.local_failure_strikes(session)
        if (
            request.estimated_input_tokens is not None
            and request.estimated_input_tokens > self.cascade_policy.cold_prefill_tokens
        ):
            return CascadeDecision(
                target="cloud",
                burst=True,
                reason="cold_prefill_burst",
                local_strikes=strikes,
            )
        if strikes >= self.cascade_policy.failure_strikes_threshold:
            return CascadeDecision(
                target="cloud",
                burst=True,
                reason="local_failure_strikes",
                local_strikes=strikes,
            )
        return CascadeDecision(
            target="local",
            burst=False,
            reason="local_default",
            local_strikes=strikes,
        )

    def local_failure_strikes(self, key: str) -> int:
        with self._lock:
            return self._local_failure_strikes.get(key, 0)

    def record_local_failure(self, key: str) -> int:
        with self._lock:
            strikes = self._local_failure_strikes.get(key, 0) + 1
            self._local_failure_strikes[key] = strikes
            return strikes

    def record_local_success(self, key: str) -> None:
        with self._lock:
            self._local_failure_strikes.pop(key, None)

    def route(
        self,
        request: RoutingRequest,
        *,
        healthy_models: Collection[str] | None = None,
        latency_metrics: Mapping[str, float] | None = None,
    ) -> RoutingDecision:
        key = session_key(
            session_id=request.session_id,
            system_prompt=request.system_prompt,
            first_user_message=request.first_user_message,
        )
        try:
            explicit_tier = self.registry.resolve_alias(request.model_alias)
        except RegistryError:
            # Native app model IDs are valid inputs too; classify them when
            # they are not one of Zhunt's explicit aliases.
            explicit_tier = None
        classification: Classification | None = None

        if explicit_tier is not None:
            selected = self._select_model(
                explicit_tier,
                request=request,
                healthy_models=healthy_models,
                latency_metrics=latency_metrics,
            )
            return RoutingDecision(
                session_key=key,
                requested_alias=request.model_alias,
                tier=explicit_tier,
                model=selected,
                classification=None,
                explicit_override=True,
                reused_session_route=False,
            )

        classification = self.classifier.classify(request.classification_input())
        sticky = self.stickiness.choose(
            session_key=key,
            classified_tier=classification.tier,
            select_model=lambda tier: self._select_model(
                tier,
                request=request,
                healthy_models=healthy_models,
                latency_metrics=latency_metrics,
            ),
        )
        if healthy_models is not None and sticky.route.model not in healthy_models:
            self.stickiness.clear(key)
            sticky = self.stickiness.choose(
                session_key=key,
                classified_tier=classification.tier,
                select_model=lambda tier: self._select_model(
                    tier,
                    request=request,
                    healthy_models=healthy_models,
                    latency_metrics=latency_metrics,
                ),
            )
        return RoutingDecision(
            session_key=key,
            requested_alias=request.model_alias,
            tier=sticky.route.tier,
            model=sticky.route.model,
            classification=classification,
            explicit_override=False,
            reused_session_route=not sticky.changed,
            escalation_count=self._failure_count(key),
        )

    def escalate(
        self,
        decision: RoutingDecision,
        failure: FailureKind,
        *,
        estimated_input_tokens: int | None = None,
        estimated_output_tokens: int = 1,
        healthy_models: Collection[str] | None = None,
        latency_metrics: Mapping[str, float] | None = None,
    ) -> RoutingDecision:
        with self._lock:
            strikes = self._failure_counts.get(decision.session_key, 0) + 1
            self._failure_counts[decision.session_key] = strikes
            self._promoted_sessions[decision.session_key] = 0

        target_tier = (
            Tier.highest() if strikes >= 2 else decision.tier.next_higher()
        )
        request = RoutingRequest(
            model_alias=decision.requested_alias,
            user_text="",
            first_user_message="",
            estimated_input_tokens=estimated_input_tokens,
            estimated_output_tokens=estimated_output_tokens,
        )
        promoted = self.stickiness.choose(
            session_key=decision.session_key,
            classified_tier=target_tier,
            select_model=lambda tier: self._select_model(
                tier,
                request=request,
                healthy_models=healthy_models,
                latency_metrics=latency_metrics,
            ),
        )
        return replace(
            decision,
            tier=promoted.route.tier,
            model=promoted.route.model,
            reused_session_route=not promoted.changed,
            escalation_count=strikes,
            failure=failure,
        )

    def reroute_same_tier(
        self,
        decision: RoutingDecision,
        request: RoutingRequest,
        *,
        healthy_models: Collection[str],
        failure: FailureKind = FailureKind.PROVIDER_ERROR,
        latency_metrics: Mapping[str, float] | None = None,
    ) -> RoutingDecision:
        """Choose a replacement model without promoting the capability tier."""

        self.stickiness.clear(decision.session_key)
        sticky = self.stickiness.choose(
            session_key=decision.session_key,
            classified_tier=decision.tier,
            select_model=lambda tier: self._select_model(
                tier,
                request=request,
                healthy_models=healthy_models,
                latency_metrics=latency_metrics,
            ),
        )
        return replace(
            decision,
            model=sticky.route.model,
            reused_session_route=False,
            failure=failure,
        )

    def record_success(self, decision: RoutingDecision) -> None:
        """Reset failure telemetry after an upstream request completes cleanly."""

        should_decay = False
        with self._lock:
            self._failure_counts.pop(decision.session_key, None)
            if decision.session_key in self._promoted_sessions:
                clean_turns = self._promoted_sessions[decision.session_key] + 1
                if clean_turns >= self._CLEAN_TURNS_TO_DECAY:
                    self._promoted_sessions.pop(decision.session_key, None)
                    should_decay = True
                else:
                    self._promoted_sessions[decision.session_key] = clean_turns
        if should_decay:
            self.stickiness.clear(decision.session_key)

    def _select_model(
        self,
        tier: Tier,
        *,
        request: RoutingRequest,
        healthy_models: Collection[str] | None,
        latency_metrics: Mapping[str, float] | None = None,
    ) -> str:
        input_tokens = (
            request.estimated_input_tokens
            if request.estimated_input_tokens is not None
            else 1
        )
        return self.registry.select_model(
            tier,
            input_tokens=input_tokens,
            output_tokens=request.estimated_output_tokens,
            healthy_models=healthy_models,
            latency_metrics=latency_metrics,
            latency_weight=self.latency_weight,
        ).model

    def _failure_count(self, key: str) -> int:
        with self._lock:
            return self._failure_counts.get(key, 0)
