"""Cover platform for Flic Hub Virtual Devices."""
import logging
from typing import Any

from homeassistant.components.cover import CoverEntity, CoverDeviceClass, CoverEntityFeature
from homeassistant.core import HomeAssistant, Event
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from pyflichub.flichub import FlicHubInfo
from pyflichub.twist_controller import RateDetentController

from . import FlicHubEntryData
from .const import CONF_DEADBAND_ENTER, CONF_DEADBAND_EXIT
from .const import CONF_DIAL_MODE_PREFIX, DIAL_MODE_DIRECT, DIAL_MODE_JOYSTICK
from .const import DOMAIN, DATA_BUTTONS, DATA_HUB, DATA_VIRTUAL_DEVICES, get_button_by_id
from .const import EVENT_VIRTUAL_DEVICE_UPDATE, EVENT_DATA_META_DATA, EVENT_DATA_VALUES
from .entity import FlicHubButtonEntity

_LOGGER: logging.Logger = logging.getLogger(__package__)

async def async_setup_entry(hass: HomeAssistant, entry, async_add_devices):
    """Set up the cover platform."""
    data_entry: FlicHubEntryData = hass.data[DOMAIN][entry.entry_id]
    flic_hub = data_entry.coordinator.data[DATA_HUB]

    # Add existing virtual devices
    virtual_devices = entry.data.get(DATA_VIRTUAL_DEVICES, [])
    devices = []
    for device_info in virtual_devices:
        if device_info.get("dimmable_type") == "Blind":
            button_id = device_info.get("button_id")
            virtual_device_id = device_info.get("virtual_device_id")
            button = get_button_by_id(data_entry.coordinator.data[DATA_BUTTONS], button_id)
            if button:
                devices.append(
                    FlicHubVirtualBlind(
                        hass,
                        data_entry.coordinator,
                        entry,
                        button.serial_number,
                        virtual_device_id,
                        flic_hub
                    )
                )

    if devices:
        async_add_devices(devices)

    def async_add_virtual_device(device_info):
        """Add virtual device dynamically."""
        if device_info.get("dimmable_type") == "Blind":
            button_id = device_info.get("button_id")
            virtual_device_id = device_info.get("virtual_device_id")
            button = get_button_by_id(data_entry.coordinator.data[DATA_BUTTONS], button_id)
            if button:
                async_add_devices([
                    FlicHubVirtualBlind(
                        hass,
                        data_entry.coordinator,
                        entry,
                        button.serial_number,
                        virtual_device_id,
                        flic_hub
                    )
                ])

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{DOMAIN}_{entry.entry_id}_add_virtual_device", async_add_virtual_device)
    )


def _clamp01(x: float) -> float:
    """Clamp a value to the 0.0-1.0 range."""
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return x


class FlicHubVirtualBlind(FlicHubButtonEntity, CoverEntity):
    """Flic Hub Virtual Blind class.

    Supports two independently-selectable dial control modes, set per
    virtual device via the integration's options flow (same "dial mode"
    dropdown pattern used for lights - see light.py for full details):

    - "direct" (default): the Twist's raw rotation value (a float 0.0-1.0)
      is applied to position immediately and proportionally, no ramping.
    - "joystick": the original upstream behavior via RateDetentController.
    """

    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.BLIND
    _attr_supported_features = CoverEntityFeature.SET_POSITION

    def __init__(self, hass: HomeAssistant, coordinator, config_entry, serial_number: str, virtual_device_id: str, flic_hub: FlicHubInfo):
        """Initialize the virtual cover."""
        super().__init__(coordinator, config_entry, serial_number, flic_hub)
        self._virtual_device_id = virtual_device_id

        # Entity attributes
        self._attr_unique_id = f"{self.serial_number}-{virtual_device_id}"
        self._attr_name = virtual_device_id

        # State
        self._position = 100 # Default open

        # Per-device dial mode (see class docstring). Keyed on
        # (button bdaddr, virtual_device_id) to stay collision-proof even if
        # two different Twists' virtual devices happen to share a name -
        # this must exactly match the key format built in config_flow.py.
        dial_mode_key = f"{CONF_DIAL_MODE_PREFIX}{virtual_device_id} [{self.button.bdaddr}]"
        self._dial_mode = config_entry.options.get(dial_mode_key, DIAL_MODE_DIRECT)

        self._position_controller = None
        if self._dial_mode == DIAL_MODE_JOYSTICK:
            self._position_controller = RateDetentController(
                cfg={
                    "minOutPct": 0,
                    "maxOutPct": 100,
                    "deadbandEnter": config_entry.options.get(CONF_DEADBAND_ENTER, 2),
                    "deadbandExit": config_entry.options.get(CONF_DEADBAND_EXIT, 5),
                },
                on_change_callback=self._on_position_change,
                loop=hass.loop
            )

    def _on_position_change(self, new_position_pct: int) -> None:
        """Handle smoothed position changes from the RateDetentController (joystick mode only)."""
        self._position = new_position_pct
        self.schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_VIRTUAL_DEVICE_UPDATE, self._event_callback)
        )

    async def async_will_remove_from_hass(self) -> None:
        """Run when entity will be removed from hass."""
        await super().async_will_remove_from_hass()
        if self._position_controller:
            self._position_controller.stop()

    def _event_callback(self, event: Event):
        """Handle virtual device update event."""
        meta_data = event.data.get(EVENT_DATA_META_DATA, {})
        button_id = meta_data.get("button_id")
        virtual_device_id = meta_data.get("virtual_device_id")

        button = self.button
        if button_id not in [self.serial_number, button.bdaddr if button else None] or virtual_device_id != self._virtual_device_id:
            return

        values = event.data.get(EVENT_DATA_VALUES, {})

        # The values themselves are always floating point numbers between 0 and 1
        if "position" in values:
            if self._dial_mode == DIAL_MODE_JOYSTICK and self._position_controller:
                self._position_controller.update_raw(values["position"] * 100)
            else:
                # Direct mapping: apply immediately and proportionally, no smoothing/ramping.
                self._position = int(round(_clamp01(values["position"]) * 100))

        self.schedule_update_ha_state()

    @property
    def current_cover_position(self) -> int | None:
        """Return current position of cover. None is unknown, 0 is closed, 100 is fully open."""
        return self._position

    @property
    def is_closed(self) -> bool | None:
        """Return if the cover is closed or not."""
        if self._position is None:
            return None
        return self._position == 0

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the cover to a specific position."""
        position = kwargs.get("position", 100)
        client = self.coordinator.hass.data[DOMAIN][self.config_entry.entry_id].client
        values = {"position": position / 100.0}
        self._position = position
        if self._position_controller:
            self._position_controller.actual_out_pct = position
        client.send_virtual_device_update_state("Blind", self._virtual_device_id, values)
        self.async_write_ha_state()
