"""v0.46.0 sensors: convertible top, maintenance, protection and driving modes.

The fields are built into a real vehicle_status_updates protobuf, serialized,
parsed back and run through the same parser the websocket uses. The tests then
check the stored CarAttribute and the state the entity reports.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.mbapi2020.binary_sensor import MercedesMEBinarySensor
from custom_components.mbapi2020.const import SENSORS, BinarySensors, SensorConfigFields as scf
from custom_components.mbapi2020.proto import vehicle_events_pb2
from custom_components.mbapi2020.sensor import MercedesMESensor, _create_sensor_if_eligible

from .conftest import make_client
from .fixtures.build import SYNTH_VIN, roundtrip

_NEW_SENSORS = (
    "rooftopstatus",
    "assystOilQuantity",
    "assystOilWarning",
    "oilWarningLevel",
    "vehicleHealthStatus",
    "overallRange",
    "towProtectionActivationStatus",
    "interiorProtectionActivationStatus",
    "valetDrivingMode",
)
_NEW_BINARY = ("rooftopOpen", "warningBrakeLiningWear", "panicAlarmActive")


def _message(*, rooftop: int | None = 1, full_update: bool = True) -> vehicle_events_pb2.PushMessage:
    message = vehicle_events_pb2.PushMessage()
    message.vehicle_status_updates.sequence_number = 7
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.fin_or_vin = SYNTH_VIN
    update.full_update = full_update

    if rooftop is not None:
        update.rooftopstatus.value = rooftop
        update.rooftopstatus.metadata.status = 0  # mark present even when value is the proto default 0
        update.rooftopstatus.metadata.timestamp.seconds = 1_764_000_000
    update.assyst_oil_quantity.value = 7  # REFILL_1LTR
    update.assyst_oil_warning.value = 1  # REFILL_LTR
    update.oil_warning_level.value = 2  # UNDERFILL
    update.vehicle_health_status.value = 1  # YELLOW
    update.tow_protection_activation_status.value = 1  # ON
    update.interior_protection_activation_status.value = 1  # ON
    update.valet_driving_mode.value = 1  # OFF
    update.panic_alarm_active.value = True
    update.warningbrakeliningwear.value = True
    update.overall_range.value = 612.0
    update.overall_range.display_value = "612"
    update.overall_range.unit = 1  # KILOMETERS
    return message


def _car(**kwargs):
    client = make_client()
    client._process_vehicle_status_updates(roundtrip(_message(**kwargs)))
    return client, client.cars[SYNTH_VIN]


def _coordinator(client):
    client.config_entry.options = {}
    return SimpleNamespace(client=client, config_entry=client.config_entry, hass=None)


def test_new_definitions_are_complete() -> None:
    """Every new entry has the 14 fields the entity base class indexes."""
    for key in _NEW_SENSORS:
        assert len(SENSORS[key]) == len(scf), key
    for key in _NEW_BINARY:
        assert len(BinarySensors[key]) == len(scf), key


def test_values_reach_the_car_model() -> None:
    """Every new field lands in the expected car.py group."""
    _, car = _car()
    assert car.doors.rooftopstatus.value == 1
    assert car.odometer.assystOilQuantity.value == 7
    assert car.odometer.assystOilWarning.value == 1
    assert car.odometer.oilWarningLevel.value == 2
    assert car.odometer.vehicleHealthStatus.value == 1
    assert car.odometer.overallRange.display_value == "612"
    assert car.caralarm.towProtectionActivationStatus.value == 1
    assert car.caralarm.interiorProtectionActivationStatus.value == 1
    assert car.caralarm.valetDrivingMode.value == 1
    assert car.caralarm.panicAlarmActive.value is True
    assert car.binarysensors.warningBrakeLiningWear.value is True


@pytest.mark.parametrize(("raw", "is_open"), [(0, True), (1, True), (2, False)])
def test_convertible_top_open_binary_sensor(raw: int, is_open: bool) -> None:
    """Closed-and-locked is the only 'closed' state; unlocked means the top is moving."""
    client, _ = _car(rooftop=raw)
    sensor = MercedesMEBinarySensor(
        internal_name="rooftopOpen",
        config=BinarySensors["rooftopOpen"],
        vin=SYNTH_VIN,
        coordinator=_coordinator(client),
    )
    assert sensor.is_on is is_open


def test_convertible_top_status_sensor_state() -> None:
    """The status sensor exposes the raw enum value; labels come from the translations."""
    client, _ = _car(rooftop=2)
    sensor = MercedesMESensor(
        internal_name="rooftopstatus", config=SENSORS["rooftopstatus"], vin=SYNTH_VIN, coordinator=_coordinator(client)
    )
    sensor._state = sensor._get_car_value("doors", "rooftopstatus", "value", None)
    assert sensor.state == 2
    assert sensor._attr_translation_key == "rooftopstatus"


def test_bool_binary_sensors() -> None:
    """Brake lining wear and panic alarm are plain booleans."""
    client, _ = _car()
    for key in ("warningBrakeLiningWear", "panicAlarmActive"):
        sensor = MercedesMEBinarySensor(
            internal_name=key, config=BinarySensors[key], vin=SYNTH_VIN, coordinator=_coordinator(client)
        )
        assert sensor.is_on is True, key


def test_fields_the_car_does_not_send_create_no_entity() -> None:
    """A full update without the field marks it status 4: no empty entity is created."""
    client = make_client()
    message = vehicle_events_pb2.PushMessage()
    message.vehicle_status_updates.sequence_number = 1
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.fin_or_vin = SYNTH_VIN
    update.full_update = True
    update.rangeelectric.value = 100  # something unrelated so the car exists
    client._process_vehicle_status_updates(roundtrip(message))
    car = client.cars[SYNTH_VIN]
    coordinator = _coordinator(client)

    for key in _NEW_SENSORS:
        assert _create_sensor_if_eligible(key, SENSORS[key], car, coordinator, False) is None, key


def test_translations_cover_every_enum_value() -> None:
    """Each enum sensor has a French and English label for every proto value."""
    import json  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    descriptor = vehicle_events_pb2.VehicleStatusUpdate.DESCRIPTOR
    proto_field = {
        "rooftopstatus": "rooftopstatus",
        "assystoilquantity": "assyst_oil_quantity",
        "assystoilwarning": "assyst_oil_warning",
        "oilwarninglevel": "oil_warning_level",
        "vehiclehealthstatus": "vehicle_health_status",
        "towprotectionactivationstatus": "tow_protection_activation_status",
        "interiorprotectionactivationstatus": "interior_protection_activation_status",
        "valetdrivingmode": "valet_driving_mode",
    }
    root = Path(__file__).resolve().parent.parent / "custom_components" / "mbapi2020" / "translations"
    for lang in ("fr", "en", "de"):
        sensors = json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))["entity"]["sensor"]
        for key, field in proto_field.items():
            enum = descriptor.fields_by_name[field].message_type.fields_by_name["value"].enum_type
            expected = {str(v.number) for v in enum.values}
            assert set(sensors[key]["state"]) == expected, (lang, key)


def test_fields_the_car_sends_create_their_entity() -> None:
    """The counterpart: with the data present every new sensor is created."""
    client, car = _car()
    coordinator = _coordinator(client)
    for key in _NEW_SENSORS:
        assert _create_sensor_if_eligible(key, SENSORS[key], car, coordinator, False) is not None, key
