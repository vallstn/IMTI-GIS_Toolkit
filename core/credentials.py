"""Secure credential storage backed by the QGIS Authentication Database.

Previous releases saved portal passwords / tokens as clear text in ``QgsSettings``
(``QGIS3.ini`` / registry). Secrets are now kept in the QGIS authentication database
(encrypted with the user's QGIS master password) via ``QgsApplication.authManager()``;
``QgsSettings`` only stores the opaque auth-config id.

Rules:
  * Only call from the GUI thread (the master-password prompt is a dialog).
  * Never falls back to plain-text storage - if the auth DB is unavailable the
    secret simply is not persisted (the value typed in the dialog still works for the session).
"""

from __future__ import annotations

from collections.abc import Mapping

from qgis.core import QgsApplication, QgsAuthMethodConfig, QgsSettings

from .logging_utils import log_warning

_SETTINGS_PREFIX = "imti_gis_toolkit/auth_cfg"
_CONFIG_METHOD = "Basic"  # any registered method works; only the config map is used for storage

# provider key -> legacy QgsSettings keys that used to hold clear-text secrets / usernames
LEGACY_KEYS: dict[str, dict[str, str]] = {
    "SRTM": {
        "username": "eo_downloader/earthdata_user",
        "password": "eo_downloader/earthdata_pass",
        "bearer_token": "eo_downloader/earthdata_token",
    },
    "Landsat": {
        "username": "eo_downloader/usgs_user",
        "secret": "eo_downloader/usgs_secret",
    },
    "Sentinel": {
        "username": "eo_downloader/cdse_user",
        "password": "eo_downloader/cdse_pass",
    },
}


def _unpack(result, fallback):
    """PyQGIS returns ``(ok, config)`` for /Out/ parameters but ``bool`` on some builds."""
    if isinstance(result, tuple):
        ok = bool(result[0])
        cfg = result[1] if len(result) > 1 and result[1] is not None else fallback
        return ok, cfg
    return bool(result), fallback


class SecretStore:
    """Per-provider secret bag (username / password / token ...) in the QGIS auth DB."""

    def __init__(self, provider: str, settings: QgsSettings | None = None, auth_manager=None) -> None:
        self.provider = provider
        self.settings = settings or QgsSettings()
        self._am = auth_manager
        self._key = f"{_SETTINGS_PREFIX}/{provider.lower()}"

    # -- helpers ---------------------------------------------------------
    @property
    def am(self):
        return self._am or QgsApplication.authManager()

    def _ready(self) -> bool:
        am = self.am
        if am is None:
            return False
        try:
            if am.isDisabled():
                return False
            return bool(am.masterPasswordIsSet() or am.setMasterPassword(True))
        except Exception as exc:  # noqa: BLE001 - never let storage break the dialog
            log_warning(f"QGIS auth database unavailable: {exc}")
            return False

    def config_id(self) -> str:
        return str(self.settings.value(self._key, "") or "")

    # -- API -------------------------------------------------------------
    def load(self) -> dict[str, str]:
        cid = self.config_id()
        if not cid or not self._ready():
            return {}
        try:
            ok, cfg = _unpack(self.am.loadAuthenticationConfig(cid, QgsAuthMethodConfig(), True), None)
            if not ok or cfg is None:
                return {}
            return {str(k): str(v) for k, v in cfg.configMap().items()}
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Could not read stored credentials for {self.provider}: {exc}")
            return {}

    def save(self, values: Mapping[str, str]) -> bool:
        clean = {k: str(v) for k, v in values.items() if v not in (None, "")}
        if not clean:
            self.clear()
            return True
        if not self._ready():
            return False
        try:
            cid = self.config_id()
            cfg = QgsAuthMethodConfig(_CONFIG_METHOD)
            cfg.setName(f"IMTI-GIS Toolkit - {self.provider}")
            cfg.setConfigMap(clean)
            if cid:
                cfg.setId(cid)
                ok, _ = _unpack(self.am.updateAuthenticationConfig(cfg), cfg)
                if ok:
                    return True
            ok, cfg = _unpack(self.am.storeAuthenticationConfig(cfg), cfg)
            if ok:
                self.settings.setValue(self._key, cfg.id())
            return ok
        except Exception as exc:  # noqa: BLE001
            log_warning(f"Could not store credentials for {self.provider}: {exc}")
            return False

    def clear(self) -> None:
        cid = self.config_id()
        if cid:
            try:
                self.am.removeAuthenticationConfig(cid)
            except Exception as exc:  # noqa: BLE001
                log_warning(f"Could not remove stored credentials for {self.provider}: {exc}")
        self.settings.remove(self._key)

    def migrate_legacy_plaintext(self) -> dict[str, str]:
        """Move clear-text secrets from QgsSettings into the auth DB, then delete them.

        Returns the migrated values so the dialog can pre-fill its fields. If the auth DB is not
        usable the legacy keys are still removed (the user simply retypes the password once) -
        leaving secrets in plain text is worse than losing the convenience.
        """
        legacy = LEGACY_KEYS.get(self.provider, {})
        found: dict[str, str] = {}
        for field_name, skey in legacy.items():
            val = self.settings.value(skey, "")
            if val:
                found[field_name] = str(val)
        if not found:
            return {}
        if not self.config_id():
            self.save(found)
        for skey in legacy.values():
            self.settings.remove(skey)
        return found
