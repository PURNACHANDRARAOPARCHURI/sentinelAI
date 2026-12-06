"""Rules + settings cache with version-key invalidation.

Neon (rules, settings tables) is the source of truth -> published to Redis cfg:rules / cfg:settings,
cfg:version bumped -> every API process compares cfg:version (already in the per-txn pipeline)
with its in-process copy and reloads only when it changed. Redis down: keep the in-process copy.
"""

from __future__ import annotations

import time
from typing import Any

import structlog
from sqlalchemy import select

from app.adapters.resilience import ServiceUnavailable
from app.db.models import Rule, Setting
from app.scoring.decision import DEFAULT_SETTINGS
from app.scoring.rules import DEFAULT_RULES

log = structlog.get_logger()
SETTINGS_KEY = "decision"


def rule_to_dict(r: Rule) -> dict[str, Any]:
    return {
        "id": r.id,
        "name": r.name,
        "kind": r.kind,
        "params": r.params,
        "action": r.action,
        "enabled": r.enabled,
    }


class ConfigCache:
    def __init__(self) -> None:
        self.version: str | None = None
        self.rules: list[dict[str, Any]] = list(DEFAULT_RULES)
        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.loaded = False
        self.loaded_at = 0.0

    @staticmethod
    async def seed_defaults(adapters: Any) -> None:
        """Idempotent: if the rules table is empty, persist DEFAULT_RULES so Neon stays the source of truth.
        New settings take the loaded bundle's expected-cost thresholds (what the golden benchmark measured);
        an existing settings row is an admin decision and is never overwritten - only flagged if it differs."""
        from app.scoring.bundle import get_bundle

        b = get_bundle()
        trained = (
            {}
            if b.heuristic
            else {k: float(v) for k, v in (b.thresholds or {}).items() if k in ("approve_below", "review_at")}
        )

        async def q(s: Any) -> dict[str, Any] | None:
            if (await s.execute(select(Rule.id).limit(1))).first() is None:
                for r in DEFAULT_RULES:
                    s.add(Rule(**r))
            st = await s.get(Setting, SETTINGS_KEY)
            if st is None:
                s.add(Setting(key=SETTINGS_KEY, value={**DEFAULT_SETTINGS, **trained}, version=1))
                return None
            return dict(st.value or {})

        existing = await adapters.db.run(q)
        if existing is not None and trained:
            live = {k: float(existing.get(k, DEFAULT_SETTINGS[k])) for k in trained}
            if live != trained:
                log.warning(
                    "thresholds_differ_from_bundle",
                    live=live,
                    bundle=trained,
                    hint="set them on the admin Settings page (PUT /v1/settings) to use the trained values",
                )

    async def load_from_db(self, adapters: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        async def q(s: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            rules = [rule_to_dict(r) for r in (await s.execute(select(Rule))).scalars()]
            st = await s.get(Setting, SETTINGS_KEY)
            return rules, {**DEFAULT_SETTINGS, **(st.value if st else {})}

        return await adapters.db.run(q)

    async def ensure(self, adapters: Any, redis_version: str | None, *, redis_ok: bool = True) -> None:
        if self.loaded and (not redis_ok or redis_version == self.version):
            return
        if redis_ok:
            try:
                rules = await adapters.hot.get_json("cfg:rules")
                settings = await adapters.hot.get_json("cfg:settings")
                if rules is not None and settings is not None:
                    self._set(rules, settings, redis_version)
                    return
            except ServiceUnavailable:
                redis_ok = False
        # Redis empty or down -> Neon -> (re)publish to Redis
        try:
            rules, settings = await self.load_from_db(adapters)
            if not rules:
                rules = list(DEFAULT_RULES)
        except ServiceUnavailable:
            if not self.loaded:
                log.warning("config_defaults_in_use")
                self._set(list(DEFAULT_RULES), dict(DEFAULT_SETTINGS), None)
            return
        version = None
        if redis_ok:
            try:
                version = await self.publish(adapters, rules, settings)
            except ServiceUnavailable:
                pass
        self._set(rules, settings, version)

    async def publish(self, adapters: Any, rules: list[dict[str, Any]], settings: dict[str, Any]) -> str:
        await adapters.hot.set_config("cfg:rules", rules)
        v = await adapters.hot.set_config("cfg:settings", settings)
        self._set(rules, settings, str(v))
        return str(v)

    def _set(self, rules: list[dict[str, Any]], settings: dict[str, Any], version: str | None) -> None:
        self.rules, self.settings, self.version = rules, {**DEFAULT_SETTINGS, **settings}, version
        self.loaded, self.loaded_at = True, time.time()


config_cache = ConfigCache()
