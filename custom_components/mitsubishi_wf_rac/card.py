"""Serving the system card and loading it into every dashboard.

The card ships inside the integration, so the frontend has to be told about
it: the file is exposed as a static path and added as an extra module, which
saves the user from adding a dashboard resource by hand.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig  # type: ignore[attr-defined]
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_FILE = "mitsubishi-wf-rac-system-card.js"
CARD_URL = f"/{DOMAIN}/{CARD_FILE}"
CARD_PATH = Path(__file__).parent / "frontend" / CARD_FILE
_DATA_KEY = f"{DOMAIN}_card_registered"
_NOTICE_KEY = f"{DOMAIN}_card_announced"
NOTICE_ID = f"{DOMAIN}_system_card"
_NOTICE_STORE_KEY = f"{DOMAIN}.notices"
_NOTICE_STORE_VERSION = 1
_README = "https://github.com/blues-sechseck/Mitsubishi-WF-RAC-Integration#system-card"

# Shown once per installation. Persistent notifications take plain text, not
# the integration's translation files, so the languages the card speaks are
# kept here.
NOTICE: dict[str, tuple[str, str]] = {
    "en": (
        "New: system card for your multi-split",
        'The Mitsubishi WF-RAC integration now includes a dashboard card that shows the outdoor unit with its indoor units, and the refrigerant circuit with live readings. To add it, edit a dashboard, add a card and search for "Mitsubishi WF-RAC system". [How to set it up]({url})',
    ),
    "de": (
        "Neu: Systemkarte für deine Multi-Split",
        "Die Mitsubishi-WF-RAC-Integration bringt jetzt eine Dashboard-Karte mit. Sie zeigt die Außeneinheit mit ihren Innengeräten und den Kältekreis mit Live-Werten. Zum Hinzufügen ein Dashboard bearbeiten, eine Karte hinzufügen und nach „Mitsubishi WF-RAC system“ suchen. [Einrichtung]({url})",
    ),
    "es": (
        "Nuevo: tarjeta del sistema para tu multi-split",
        "La integración Mitsubishi WF-RAC incluye ahora una tarjeta de panel que muestra la unidad exterior con sus unidades interiores y el circuito frigorífico con valores en directo. Para añadirla, edita un panel, añade una tarjeta y busca «Mitsubishi WF-RAC system». [Cómo configurarla]({url})",
    ),
    "fr": (
        "Nouveau : carte système pour votre multi-split",
        "L'intégration Mitsubishi WF-RAC comprend désormais une carte de tableau de bord qui affiche l'unité extérieure avec ses unités intérieures, ainsi que le circuit frigorifique avec les valeurs en direct. Pour l'ajouter, modifiez un tableau de bord, ajoutez une carte et cherchez « Mitsubishi WF-RAC system ». [Mise en place]({url})",
    ),
    "it": (
        "Novità: scheda di sistema per il tuo multi-split",
        "L'integrazione Mitsubishi WF-RAC include ora una scheda per la plancia che mostra l'unità esterna con le sue unità interne e il circuito frigorifero con i valori in tempo reale. Per aggiungerla, modifica una plancia, aggiungi una scheda e cerca \"Mitsubishi WF-RAC system\". [Come configurarla]({url})",
    ),
    "ja": (
        "新機能：マルチエアコン用システムカード",
        "Mitsubishi WF-RAC 統合に、室外機と室内機、そして冷媒回路をライブ値で表示するダッシュボードカードが加わりました。ダッシュボードを編集し、カードを追加して「Mitsubishi WF-RAC system」を検索してください。[設定方法]({url})",
    ),
    "lt": (
        "Nauja: sistemos kortelė jūsų multi-split sistemai",
        "Mitsubishi WF-RAC integracijoje dabar yra prietaisų skydelio kortelė, rodanti lauko bloką su vidiniais blokais ir šaltnešio kontūrą su realiojo laiko reikšmėmis. Norėdami ją pridėti, redaguokite prietaisų skydelį, pridėkite kortelę ir ieškokite „Mitsubishi WF-RAC system“. [Kaip nustatyti]({url})",
    ),
    "lv": (
        "Jaunums: sistēmas kartīte jūsu multi-split sistēmai",
        "Mitsubishi WF-RAC integrācijā tagad ir informācijas paneļa kartīte, kas rāda ārējo iekārtu ar tās iekšējām iekārtām un dzesēšanas kontūru ar reāllaika vērtībām. Lai to pievienotu, rediģējiet informācijas paneli, pievienojiet kartīti un meklējiet “Mitsubishi WF-RAC system”. [Kā iestatīt]({url})",
    ),
    "nl": (
        "Nieuw: systeemkaart voor je multi-split",
        'De Mitsubishi WF-RAC-integratie bevat nu een dashboardkaart die de buitenunit met de binnenunits toont, en het koudemiddelcircuit met live waarden. Bewerk een dashboard, voeg een kaart toe en zoek naar "Mitsubishi WF-RAC system" om hem toe te voegen. [Instellen]({url})',
    ),
    "pl": (
        "Nowość: karta systemu dla Twojego multi-splitu",
        "Integracja Mitsubishi WF-RAC zawiera teraz kartę pulpitu, która pokazuje jednostkę zewnętrzną z jednostkami wewnętrznymi oraz obieg czynnika z bieżącymi odczytami. Aby ją dodać, edytuj pulpit, dodaj kartę i wyszukaj „Mitsubishi WF-RAC system”. [Konfiguracja]({url})",
    ),
    "sv": (
        "Nytt: systemkort för ditt multisplit-system",
        "Integrationen Mitsubishi WF-RAC har nu ett instrumentpanelskort som visar utomhusenheten med dess inomhusenheter och köldmediekretsen med aktuella värden. Lägg till det genom att redigera en instrumentpanel, lägga till ett kort och söka efter ”Mitsubishi WF-RAC system”. [Så ställer du in det]({url})",
    ),
    "tr": (
        "Yeni: multi-split sisteminiz için sistem kartı",
        'Mitsubishi WF-RAC entegrasyonu artık dış üniteyi iç üniteleriyle birlikte ve soğutucu devresini canlı değerlerle gösteren bir pano kartı içeriyor. Eklemek için bir panoyu düzenleyin, kart ekleyin ve "Mitsubishi WF-RAC system" araması yapın. [Kurulum]({url})',
    ),
    "zh-hans": (
        "新功能：多联机系统卡片",
        "Mitsubishi WF-RAC 集成现在附带一个仪表板卡片，可显示室外机及其室内机，以及带实时读数的制冷回路。添加方法：编辑仪表板，添加卡片并搜索“Mitsubishi WF-RAC system”。[设置说明]({url})",
    ),
    "zh-hant": (
        "新功能：多聯機系統卡片",
        "Mitsubishi WF-RAC 整合現在附帶一張儀表板卡片，可顯示室外機及其室內機，以及帶即時讀數的冷媒迴路。新增方式：編輯儀表板，新增卡片並搜尋「Mitsubishi WF-RAC system」。[設定說明]({url})",
    ),
}


def _notice_text(language: str | None) -> tuple[str, str]:
    lang = (language or "en").lower()
    title, message = NOTICE.get(lang) or NOTICE.get(lang.split("-")[0]) or NOTICE["en"]
    return title, message.format(url=_README)


def _card_digest() -> str:
    """A short fingerprint of the card file's content."""
    return hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:8]


async def async_register_card(hass: HomeAssistant) -> None:
    """Expose the card and load it once per Home Assistant instance.

    Skipped where there is no frontend or web server to serve it to (a
    headless install); the integration itself does not need either.
    """
    if hass.data.get(_DATA_KEY):
        return
    if "frontend" not in hass.config.components or getattr(hass, "http", None) is None:
        _LOGGER.debug("No frontend or web server, not registering the system card")
        return
    hass.data[_DATA_KEY] = True

    integration = await async_get_integration(hass, DOMAIN)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
    )
    # The query string makes the browser fetch the file again once it has
    # changed. The version alone is not enough: a build installed by hand
    # keeps the version of the release it was made from.
    digest = await hass.async_add_executor_job(_card_digest)
    add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}-{digest}")
    _LOGGER.debug("Registered the system card %s", CARD_URL)


async def async_announce_card(hass: HomeAssistant) -> None:
    """Point the user to the system card until they dismiss the notification.

    Only called for an outdoor unit, the one setup the card has something to
    show for. Notifications do not survive a restart, so the stored flag is
    set on dismissal: one cleared by a restart before anyone saw it comes back.
    """
    if hass.data.get(_NOTICE_KEY):
        return
    hass.data[_NOTICE_KEY] = True
    store: Store[dict[str, bool]] = Store(
        hass, _NOTICE_STORE_VERSION, _NOTICE_STORE_KEY
    )
    seen = await store.async_load() or {}
    if seen.get("system_card"):
        return

    @callback
    def _dismissed(
        update_type: persistent_notification.UpdateType,
        notifications: dict[str, persistent_notification.Notification],
    ) -> None:
        if (
            update_type is not persistent_notification.UpdateType.REMOVED
            or NOTICE_ID not in notifications
        ):
            return
        unsubscribe()
        hass.async_create_task(store.async_save({**seen, "system_card": True}))

    unsubscribe = persistent_notification.async_register_callback(hass, _dismissed)
    title, message = _notice_text(hass.config.language)
    persistent_notification.async_create(
        hass, message, title=title, notification_id=NOTICE_ID
    )
    _LOGGER.debug("Announced the system card")
