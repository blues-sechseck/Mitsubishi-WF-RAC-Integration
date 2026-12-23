"""Constants used by the mitsubishi-wf-rac component."""

from datetime import timedelta

from homeassistant.components.climate.const import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    ClimateEntityFeature,
    HVACMode,
)

DOMAIN = "mitsubishi_wf_rac"

# The module serves its API here on every firmware branch, and the port cannot
# be changed on the device - only the scheme differs (plain http on the older
# WF-RAC branch). Used as the manual-setup default and as the fallback when a
# discovery announcement carries something else.
DEFAULT_PORT = 51443

MIN_TIME_BETWEEN_UPDATES = timedelta(seconds=60)

CONF_OPERATOR_ID = "operator_id"
CONF_AIRCO_ID = "airco_id"
CONF_AVAILABILITY_CHECK = "availability_check"
CONF_AVAILABILITY_RETRY_LIMIT = "availability_retry_limit"
# Gates all outbound internet traffic (as opposed to local-network device
# polling) - the manufacturer's getFirmware endpoint. Off by default: unlike
# availability polling, this isn't required for the integration to work, and
# some users may not want any cloud call at all - see Device._maybe_check_firmware_update().
CONF_FIRMWARE_UPDATE_CHECK = "firmware_update_check"
# First release that may drop everything deprecated: the two swing actions,
# the swing/fan selects and the sensors that repeat the climate entity or a
# static identifier. Every text that names a removal date reads it from here.
DEPRECATION_REMOVAL_VERSION = "2027.3"
CONF_CONNECTION_METHOD = "connection_method"
# Learned, not configured: which shape of operation-data request this unit can
# be asked with. Written by ForeignWriterWatch.check_request_was_applied() the first time
# the unit answers one by changing its own settings.
#
# strict  the request carries an empty command block, no set-bits. Correct
#         everywhere the set-bit convention holds, which is everywhere we have
#         measured except one module (#329).
# echo    the block carries the unit's own settings, every set-bit set, read a
#         moment before it goes out - so the frame confirms the settings a
#         strict block would clear. What the manufacturer's app sends.
# stopped no request at all. The last resort for a unit that changes its
#         settings even when the frame confirms them: the operation-data
#         sensors and the external-temperature override are given up so the
#         unit stays usable. Not "silent", which it was stored as until
#         2026.10.1-beta6: that reads as the unit's silent operation.
CONF_STATUS_REQUEST_MODE = "status_request_mode"
STATUS_REQUEST_STRICT = "strict"
STATUS_REQUEST_ECHO = "echo"
STATUS_REQUEST_STOPPED = "stopped"
STATUS_REQUEST_STOPPED_LEGACY = "silent"

# Option, on unless set to False: whether operation data is requested from
# this unit at all. Off sends no such request, which also hands the unit back
# to its own room sensor. Separate from the stopped request mode, which is
# learned from the unit rather than chosen.
CONF_SERVICE_DATA_REQUESTS = "service_data_requests"

# Superseded by CONF_STATUS_REQUEST_MODE and read only to carry entries written
# by 2026.9.9-beta2..beta6 forward. True there means what "echo" means now.
CONF_CARRY_POWER_STATE = "carry_power_state"
ATTR_DEVICE_ID = "device_id"
ATTR_CONNECTED_ACCOUNTS = "connected_accounts"
ATTR_UPDATED_BY = "updated_by"
ATTR_ACCOUNT_EXPIRES = "account_expires"
ATTR_LED_STATUS = "led_status"
ATTR_AUTO_HEATING = "auto_heating"
ATTR_MODEL_NR = "model_nr"
ATTR_COOL_HOT_JUDGE = "cool_hot_judge"

ATTR_INSIDE_TEMPERATURE = "inside_temperature"
ATTR_OUTSIDE_TEMPERATURE = "outside_temperature"
ATTR_TARGET_TEMPERATURE = "target_temperature"

# Operation-data sensor attributes
ATTR_COMPRESSOR_FREQUENCY = "compressor_frequency"
ATTR_COMPRESSOR_FREQUENCY_RAW = "compressor_frequency_raw"
ATTR_OPERATING_CURRENT = "operating_current"
ATTR_OPERATING_CURRENT_RAW = "operating_current_raw"
ATTR_HOT_GAS_TEMP = "hot_gas_temp"
ATTR_HOT_GAS_TEMP_RAW = "hot_gas_temp_raw"
ATTR_EEV_PULSES = "eev_pulses"
ATTR_EEV_POSITION = "eev_position"
ATTR_INDOOR_COIL_TEMP = "indoor_coil_temp"
ATTR_INDOOR_COIL_OUTLET_TEMP = "indoor_coil_outlet_temp"
ATTR_INDOOR_COIL_RAW = "indoor_coil_raw"
ATTR_INDOOR_COIL_OUTLET_RAW = "indoor_coil_outlet_raw"
ATTR_OUTDOOR_COIL_TEMP = "outdoor_coil_temp"
ATTR_OUTDOOR_COIL_RAW = "outdoor_coil_raw"
ATTR_DISCHARGE_SUPERHEAT_RAW = "discharge_superheat_raw"
ATTR_PROTECTION_RAW = "protection_raw"
ATTR_INDOOR_HUMIDITY = "indoor_humidity"
ATTR_SETPOINT_COMPENSATION = "setpoint_compensation"
# Every type ServiceDataSensor is built for; the registry cleanup for units
# without an operation-data channel (reduced_status.py) names them from here.
SERVICE_DATA_SENSOR_TYPES = (
    ATTR_COMPRESSOR_FREQUENCY,
    ATTR_COMPRESSOR_FREQUENCY_RAW,
    ATTR_OPERATING_CURRENT,
    ATTR_OPERATING_CURRENT_RAW,
    ATTR_HOT_GAS_TEMP,
    ATTR_HOT_GAS_TEMP_RAW,
    ATTR_EEV_PULSES,
    ATTR_EEV_POSITION,
    ATTR_INDOOR_COIL_TEMP,
    ATTR_INDOOR_COIL_OUTLET_TEMP,
    ATTR_INDOOR_COIL_RAW,
    ATTR_INDOOR_COIL_OUTLET_RAW,
    ATTR_OUTDOOR_COIL_TEMP,
    ATTR_OUTDOOR_COIL_RAW,
    ATTR_DISCHARGE_SUPERHEAT_RAW,
    ATTR_PROTECTION_RAW,
    ATTR_INDOOR_HUMIDITY,
    ATTR_SETPOINT_COMPENSATION,
)

# New offset constants
CONF_INDOOR_OFFSET = "indoor_offset"
CONF_EXTERNAL_TEMPERATURE_SOURCE = "external_temperature_source"
CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE = "external_temperature_fallback_source"
CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET = "external_temperature_fallback_offset"
# Which of the two configured sources the injected value currently comes from.
EXTERNAL_TEMPERATURE_SOURCE_MAIN = "main"
EXTERNAL_TEMPERATURE_SOURCE_FALLBACK = "fallback"
EXTERNAL_TEMPERATURE_SOURCE_NONE = "none"
CONF_OUTDOOR_OFFSET = "outdoor_offset"
CONF_TARGET_OFFSET = "target_offset"
CONF_TARGET_OFFSET_COOL = "target_offset_cool"
CONF_TARGET_OFFSET_HEAT = "target_offset_heat"
# How far past the setting the room actually goes before the unit stops. Not a
# display correction like the offsets above: it shifts the room temperature fed
# to the unit, which is the only lever fine enough to correct this (0.25 K, vs
# whole degrees for the setpoint - the unit rounds half degrees up). Signed:
# positive for a room that goes past the setting, negative for one that stops
# short of it.
# Protocol mode numbers, mirroring HVAC_TRANSLATION below.
OPERATION_MODE_COOL = 1
OPERATION_MODE_HEAT = 2
OPERATION_MODE_DRY = 4
CONF_OVERSHOOT_COOL = "overshoot_cool"
CONF_OVERSHOOT_HEAT = "overshoot_heat"
CONF_OVERSHOOT_DRY = "overshoot_dry"
CONF_PREDICTIVE_HEATING = "predictive_heating"
CONF_PREDICTIVE_HEATING_MAX = "predictive_heating_max"
# The heating band measured on one unit needs 3.0 on its own, which is what the
# field used to allow in total. The bound is here to catch a typo: the room
# temperature byte carries -29..51.6 °C, so a correction this size only leaves
# that span for a reading no room sensor produces.
OVERSHOOT_MAX = 5.0


# The unit reports Home Leave (Vacant) for any setpoint below
# HOME_LEAVE_SETPOINT_CEILING, cooling and heating alike, whatever its Tag-248
# TempSetting says. Heating therefore follows the unit's own Heating
# TempSetting where it is known and in range, with HOME_LEAVE_TEMP_HEAT as the
# fallback and floor. Cooling does not: the unit's Cooling TempSetting reads
# 33.0°C, but the official app's away-cool mode applies 31.0°C, so the
# applied value is hardcoded.
HOME_LEAVE_SETPOINT_CEILING = 18.0
# Top of the normal range: in cooling the unit reports Home Leave from 31 on,
# so a restored normal setpoint has to stay at or under this.
NORMAL_RANGE_CEILING = 30.0
HOME_LEAVE_TEMP_HEAT = 10.0
HOME_LEAVE_TEMP_COOL = 31.0
NORMAL_TEMP = 21.0

SERVICE_SET_HORIZONTAL_SWING_MODE = "set_horizontal_swing_mode"
SERVICE_SET_VERTICAL_SWING_MODE = "set_vertical_swing_mode"
SERVICE_REQUEST_HOME_LEAVE_MODE_STATUS = "request_home_leave_mode_status"
SERVICE_SET_HOME_LEAVE_MODE = "set_home_leave_mode"
SERVICE_SET_EXTERNAL_TEMPERATURE = "set_external_temperature"
SERVICE_SET_ENERGY_TOTAL = "set_energy_total"

# Carries a new total from the reset button (button.py) to the accumulating
# sensor (sensor.py). Suffixed with the airco id so a button only reaches its
# own device's sensor.
SIGNAL_SET_ENERGY_TOTAL = f"{DOMAIN}_set_energy_total"

# A config entry is a WF-RAC module unless it says otherwise. The one other
# kind is a shared outdoor unit (outdoor.py): it has no module of its own and
# lists the entries of the indoor units that share it.
CONF_ENTRY_TYPE = "entry_type"
ENTRY_TYPE_OUTDOOR_UNIT = "outdoor_unit"
CONF_MEMBERS = "members"
# Options of an outdoor unit: a meter on it, split across its members
# (power_estimate.py). Without a power sensor the estimate is off.
CONF_POWER_SENSOR = "power_sensor"
CONF_ENERGY_SENSOR = "energy_sensor"
CONF_FAN_POWER_MIN = "fan_power_min"
CONF_FAN_POWER_MAX = "fan_power_max"
# An idle indoor unit's fan at its lowest and highest stage, in W: the range a
# spec sheet gives for an SRK25ZS-WF head, not measured.
DEFAULT_FAN_POWER_MIN = 10.0
DEFAULT_FAN_POWER_MAX = 30.0
# Sent with (entry_id, Device | None) when a module entry has finished setting
# up or is about to unload, so outdoor units can attach to it or let go.
SIGNAL_INDOOR_UNIT_CHANGED = f"{DOMAIN}_indoor_unit_changed"
# Suffixed with an indoor unit's entry id; sent when it joins or leaves an
# outdoor unit, so its copies of the outdoor unit's readings follow.
SIGNAL_OUTDOOR_MEMBERSHIP = f"{DOMAIN}_outdoor_membership"

SUPPORT_FLAGS = (
    ClimateEntityFeature.FAN_MODE
    | ClimateEntityFeature.SWING_MODE
    | ClimateEntityFeature.TARGET_TEMPERATURE
    | ClimateEntityFeature.TURN_OFF
    | ClimateEntityFeature.TURN_ON
)

SUPPORTED_HVAC_MODES = [
    HVACMode.OFF,
    HVACMode.AUTO,
    HVACMode.COOL,
    HVACMode.DRY,
    HVACMode.HEAT,
    HVACMode.FAN_ONLY,
]

HVAC_TRANSLATION = {
    HVACMode.AUTO: 0,
    HVACMode.COOL: 1,
    HVACMode.HEAT: 2,
    HVACMode.FAN_ONLY: 3,
    HVACMode.DRY: 4,
}

SWING_3D_AUTO = "3d_auto"
SWING_VERTICAL_POSITION_1 = "highest"
SWING_VERTICAL_POSITION_2 = "middle"
SWING_VERTICAL_POSITION_3 = "normal"
SWING_VERTICAL_POSITION_4 = "lowest"
SWING_VERTICAL_AUTO = "up_down_auto"

SWING_HORIZONTAL_POSITION_1 = "left_left"
SWING_HORIZONTAL_POSITION_2 = "left_center"
SWING_HORIZONTAL_POSITION_3 = "center_center"
SWING_HORIZONTAL_POSITION_4 = "center_right"
SWING_HORIZONTAL_POSITION_5 = "right_right"
SWING_HORIZONTAL_POSITION_6 = "left_right"
SWING_HORIZONTAL_POSITION_7 = "right_left"
SWING_HORIZONTAL_AUTO = "left_right_auto"


SWING_MODE_TRANSLATION = {
    SWING_VERTICAL_AUTO: 0,
    SWING_VERTICAL_POSITION_1: 1,
    SWING_VERTICAL_POSITION_2: 2,
    SWING_VERTICAL_POSITION_3: 3,
    SWING_VERTICAL_POSITION_4: 4,
}

SUPPORT_SWING_MODES = [
    SWING_VERTICAL_AUTO,
    SWING_VERTICAL_POSITION_1,
    SWING_VERTICAL_POSITION_2,
    SWING_VERTICAL_POSITION_3,
    SWING_VERTICAL_POSITION_4,
    SWING_3D_AUTO,
]

SWING_HORIZONTAL_MODE_TRANSLATION = {
    SWING_HORIZONTAL_AUTO: 0,
    SWING_HORIZONTAL_POSITION_1: 1,
    SWING_HORIZONTAL_POSITION_2: 2,
    SWING_HORIZONTAL_POSITION_3: 3,
    SWING_HORIZONTAL_POSITION_4: 4,
    SWING_HORIZONTAL_POSITION_5: 5,
    SWING_HORIZONTAL_POSITION_6: 6,
    SWING_HORIZONTAL_POSITION_7: 7,
}

SUPPORT_SWING_HORIZONTAL_MODES = [
    SWING_HORIZONTAL_AUTO,
    SWING_HORIZONTAL_POSITION_1,
    SWING_HORIZONTAL_POSITION_2,
    SWING_HORIZONTAL_POSITION_3,
    SWING_HORIZONTAL_POSITION_4,
    SWING_HORIZONTAL_POSITION_5,
    SWING_HORIZONTAL_POSITION_6,
    SWING_HORIZONTAL_POSITION_7,
    SWING_3D_AUTO,
]


FAN_QUIET = "quiet"

FAN_MODE_TRANSLATION = {
    FAN_AUTO: 0,
    FAN_QUIET: 1,
    FAN_LOW: 2,
    FAN_MEDIUM: 3,
    FAN_HIGH: 4,
}

SUPPORTED_FAN_MODES = [
    FAN_AUTO,
    FAN_QUIET,
    FAN_LOW,
    FAN_MEDIUM,
    FAN_HIGH,
]


#   openssl s_client -connect <AC_IP_ADDRESS>:51443 -showcerts </dev/null 2>/dev/null \
#       | openssl x509 -outform PEM > ac_cert.pem
AC_CERT_FILENAME = "ac_cert.pem"
