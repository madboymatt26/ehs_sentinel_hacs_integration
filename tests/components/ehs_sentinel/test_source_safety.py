"""Real EHS producer/coordinator, fake transport: no sockets or devices."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, async_fire_time_changed, mock_restore_cache_with_extra_data,
)

from custom_components.ehs_sentinel import async_send_signal_service, async_import_fsv_file_service
from custom_components.ehs_sentinel.coordinator import EHSSentinelCoordinator
from custom_components.ehs_sentinel.freshness import SourceEvidence
from custom_components.ehs_sentinel.nasa_packet import DataType, AddressClassEnum
from custom_components.ehs_sentinel.sensor import EHSSentinelSensor
from custom_components.ehs_sentinel.number import EHSSentinelNumber
from custom_components.ehs_sentinel.select import EHSSentinelSelect
from custom_components.ehs_sentinel.switch import EHSSentinelSwitch
from custom_components.ehs_sentinel.binary_sensor import EHSSentinelBinarySensor


@pytest.mark.parametrize('name,unit', [
    ('NASA_INDOOR_DHW_CURRENT_TEMP', '°C'),
    ('NASA_INDOOR_WATER_IN_TEMP', '°C'),
    ('NASA_INDOOR_WATER_OUT_TEMP', '°C'),
    ('NASA_OUTDOOR_OUT_TEMP', '°C'),
    ('NASA_OUTDOOR_CONTROL_WATTMETER_ALL_UNIT', 'kW'),
])
def test_history_measurements_opt_in_without_changing_units_or_identity(co, name, unit):
    key = co.processor._normalize_name(name)
    entity = EHSSentinelSensor(co, key, nasa_name=name)
    assert entity.state_class == 'measurement'
    assert entity.native_unit_of_measurement == unit
    assert co.nasa_repo[name]['hass_opts']['writable'] is False
    assert key.lower() in entity.unique_id.lower()


async def test_receipt_clock_stays_live_but_does_not_duplicate_recorder_attributes(hass, co):
    """Use actual entity publication and HA recorder attribute serialization."""
    import json
    import logging
    from homeassistant.components.recorder.const import SupportedDialect
    from homeassistant.components.recorder.db_schema import StateAttributes, States
    from homeassistant.core import Event
    from homeassistant.helpers.entity_component import EntityComponent

    name = 'NASA_INDOOR_DHW_CURRENT_TEMP'
    key = co.processor._normalize_name(name)
    clock, stamp = SourceEvidence.clock()
    co.source_evidence.record(name, clock, co.source_evidence.epoch, stamp)
    co.data['sensor'][key].update(value=45.0, nasa_last_seen=stamp, seen_once=True)
    entity = EHSSentinelSensor(co, key, nasa_name=name)
    component = EntityComponent(logging.getLogger(__name__), 'sensor', hass)
    await component.async_add_entities([entity])
    first = hass.states.get(entity.entity_id)
    assert first.attributes['nasa_last_seen'] == stamp
    assert first.attributes['source_fresh'] is True
    assert first.attributes['state_class'] == 'measurement'

    def recorded(state):
        event = Event('state_changed', {'entity_id': entity.entity_id, 'new_state': state,
                                       'old_state': None})
        return StateAttributes.shared_attrs_bytes_from_event(event, SupportedDialect.SQLITE)

    initial_recorded = recorded(first)
    assert 'nasa_last_seen' not in json.loads(initial_recorded)
    assert json.loads(initial_recorded)['source_fresh'] is True
    clock, new_stamp = SourceEvidence.clock()
    assert new_stamp != stamp
    co.source_evidence.record(name, clock, co.source_evidence.epoch, new_stamp)
    co.data['sensor'][key]['nasa_last_seen'] = new_stamp
    entity.async_write_ha_state()
    current = hass.states.get(entity.entity_id)
    assert current.attributes['nasa_last_seen'] == new_stamp
    assert recorded(current) == initial_recorded

    co.data['sensor'][key]['value'] = 46.0
    entity.async_write_ha_state()
    assert float(hass.states.get(entity.entity_id).state) == 46.0
    co.set_transport(False)
    entity.async_write_ha_state()
    stale = hass.states.get(entity.entity_id)
    assert stale.state == 'unavailable'
    # HA drops extra entity attributes while unavailable; the recorded state
    # transition, rather than a missing extra attribute, preserves the outage.
    assert entity.extra_state_attributes['source_fresh'] is False
    assert States.from_event(Event('state_changed', {
        'entity_id': entity.entity_id, 'new_state': stale, 'old_state': current,
    })).state == 'unavailable'
    assert 'nasa_last_seen' not in json.loads(recorded(stale))
    await component.async_remove_entity(entity.entity_id)

ROOT = Path(__file__).resolve().parents[3]
CURVE = 'VAR_IN_TEMP_WATER_LAW_TARGET_F'
DHW = 'NASA_INDOOR_DHW_SET_TEMP'


@pytest.fixture
def co(hass):
    repo = yaml.safe_load((ROOT / 'custom_components/ehs_sentinel/data/nasa_repository.yml').read_text())
    config = dict(ip='127.0.0.1', port=1234, name='Test', write_mode=True, polling=True,
                  extended_logging=False, diagnostic_logs=False, force_refresh=False,
                  polling_yaml='fetch_interval: []\ngroups: {}')
    co = EHSSentinelCoordinator(hass, MockConfigEntry(domain='ehs_sentinel', title='Test'), config, repo)
    co.indoor_address = {'class': 32, 'channel': 0, 'address': 1}
    co.outdoor_address = {'class': 16, 'channel': 0, 'address': 0}
    writer = MagicMock()
    writer.is_closing.return_value = False
    writer.drain = AsyncMock()
    co.producer.set_writer(writer)
    co.producer.CONFIRM_TIMEOUT = 0.001
    for name in (CURVE, DHW, 'NASA_DHW_OPMODE', 'NASA_DHW_POWER'):
        clock, stamp = SourceEvidence.clock()
        co.source_evidence.record(name, clock, co.source_evidence.epoch, stamp)
    return co


def receipt(co, name=CURVE, **overrides):
    clock, stamp = SourceEvidence.clock()
    return dict(received=clock, timestamp=stamp, epoch=co.source_evidence.epoch,
                source=co.expected_source(name), data_type=DataType.Resposne) | overrides


@pytest.fixture
def no_pacing():
    original = asyncio.sleep
    async def yield_only(_):
        await original(0)
    with patch('custom_components.ehs_sentinel.message_producer.asyncio.sleep', yield_only):
        yield


async def test_zero_ack_is_failure_without_resending_command(co, no_pacing):
    assert not await co.producer.write_request(CURVE, '1', read_request_after=True)
    assert co.producer.writer.write.call_count == 4  # one command, three readbacks
    assert not co._write_confirmations
    assert not co._read_confirmations


async def test_read_timeout_retries_and_returns_false(co, no_pacing):
    assert not await co.producer.read_request([CURVE], retry_mode=True)
    assert co.producer.writer.write.call_count == 3
    assert not co._read_confirmations


async def test_matching_post_command_readback_is_success(co, no_pacing):
    async def confirm():
        co.confirm_write(CURVE, 1, receipt(co))
        co.confirm_read(CURVE, receipt(co))
    co.producer.writer.drain.side_effect = confirm
    assert await co.producer.write_request(CURVE, '1', read_request_after=True)
    assert not co._write_confirmations


@pytest.mark.parametrize('overrides', [
    {'received': -1}, {'epoch': -1}, {'source': (16, 0, 0)},
    {'data_type': DataType.Nack}, {'data_type': DataType.Ack}, {'data_type': DataType.Request},
])
async def test_old_wrong_source_and_non_state_packets_do_not_ack(co, overrides):
    event = co.create_write_confirmation(CURVE, 1)
    co.confirm_write(CURVE, 1, receipt(co, **overrides))
    assert not event.is_set()
    co.confirm_write(CURVE, 2, receipt(co))
    assert not event.is_set()


async def test_partial_batch_ack_is_not_success(co, no_pacing):
    async def confirm():
        co.confirm_write(CURVE, 1, receipt(co))
    co.producer.writer.drain.side_effect = confirm
    assert not await co.producer.write_request([CURVE, DHW], ['1', '50'], read_request_after=True)
    assert not co._write_confirmations


@pytest.mark.parametrize('messages,values', [
    ([CURVE, DHW], ['1']), ([CURVE, CURVE], ['1', '2']),
    ([CURVE], ['nan']), ([CURVE], ['inf']), ([CURVE], ['6']),
    ([CURVE], ['1.2']),
    (['missing'], ['1']), (['NASA_DHW_OPMODE'], ['not-a-mode']),
])
async def test_invalid_command_sends_nothing(co, messages, values):
    assert not await co.producer.write_request(messages, values, read_request_after=True)
    co.producer.writer.write.assert_not_called()


async def test_disabled_write_mode_and_unconfirmed_path_send_nothing(co):
    co.writemode = False
    assert not await co.producer.write_request(CURVE, '1', read_request_after=True)
    co.writemode = True
    assert not await co.producer.write_request(CURVE, '1', read_request_after=False)
    co.producer.writer.write.assert_not_called()


async def test_cancellation_cleans_waiters_and_lock(co, no_pacing):
    co.producer.CONFIRM_TIMEOUT = 10
    task = asyncio.create_task(co.producer.write_request(CURVE, '1', read_request_after=True))
    for _ in range(10):
        await asyncio.sleep(0)
        if co._write_confirmations:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not co._write_confirmations
    assert not co.producer._transaction_lock.locked()


async def test_transport_failure_invalidates_sources(co, no_pacing):
    co.producer.writer.drain.side_effect = BrokenPipeError()
    assert not await co.producer.write_request(CURVE, '1', read_request_after=True)
    assert not co.is_message_fresh(CURVE)
    assert not co.source_evidence.connected


async def test_reconnect_rejects_previous_epoch_and_cached_values(co):
    old = receipt(co)
    co.set_transport(False)
    co.set_transport(True)
    assert not co.is_message_fresh(CURVE)
    event = co.create_write_confirmation(CURVE, 1)
    co.confirm_write(CURVE, 1, old)
    assert not event.is_set()
    assert not co.source_evidence.record(CURVE, old['received'], old['epoch'], old['timestamp'])


async def test_unchanged_valid_packet_refreshes_only_its_register(co):
    co.source_evidence.receipts.clear()
    packet = co.producer._build_default_request_packet()
    packet.set_packet_source_address_class(AddressClassEnum.Indoor)
    packet.set_packet_source_channel(0)
    packet.set_packet_source_address(1)
    packet.set_packet_data_type(DataType.Notification)
    packet.set_packet_messages([co.producer._build_message(CURVE, 10)])
    await co.process_packet(packet.to_raw(), receipt(co))
    assert co.is_message_fresh(CURVE)
    assert not co.is_message_fresh(DHW)
    before = co.source_evidence.receipts[CURVE]
    await co.process_packet(packet.to_raw(), receipt(co))
    assert co.source_evidence.receipts[CURVE][0] >= before[0]
    key = co.processor._normalize_name(CURVE)
    assert co.data['number'][key]['value'] == 1
    assert co.data['number'][key]['nasa_last_seen'].endswith('+00:00')


async def test_parallel_worker_cannot_move_clock_backwards(co):
    old = receipt(co)
    clock, stamp = SourceEvidence.clock()
    co.source_evidence.record(CURVE, clock + 1, co.source_evidence.epoch, stamp)
    assert not co.source_evidence.record(CURVE, old['received'], old['epoch'], old['timestamp'])


async def test_source_expiry_and_fsv_poll_budget(co):
    clock, _ = SourceEvidence.clock()
    co.source_evidence.receipts[CURVE] = (clock - 901, '2000-01-01T00:00:00+00:00')
    assert not co.is_message_fresh(CURVE)
    co.polling_yaml = {'groups': {'FSV': ['ENUM_IN_FSV_3011']},
                       'fetch_interval': [{'name': 'FSV', 'enable': True, 'schedule': '30m'}]}
    assert co.message_max_age('ENUM_IN_FSV_3011') == 3630
    assert co.message_max_age(CURVE) == 900
    co.polling = False
    assert co.message_max_age('ENUM_IN_FSV_3011') == 900


@pytest.mark.parametrize('platform,cls,name,value', [
    ('sensor', EHSSentinelSensor, 'NASA_INDOOR_DHW_CURRENT_TEMP', '45'),
    ('number', EHSSentinelNumber, DHW, '50'),
    ('select', EHSSentinelSelect, 'NASA_DHW_OPMODE', 'Eco'),
    ('switch', EHSSentinelSwitch, 'NASA_DHW_POWER', 'on'),
    ('binary_sensor', EHSSentinelBinarySensor, 'NASA_DHW_POWER', 'on'),
])
async def test_restore_is_not_evidence_and_never_overwrites_packet(hass, co, platform, cls, name, value):
    co.source_evidence.receipts.clear()
    key = co.processor._normalize_name(name)
    co.data.setdefault(platform, {}).setdefault(key, {'value': None, 'seen_once': False})
    entity = cls(co, key, nasa_name=name)
    entity.hass = hass
    restored = State(f'{platform}.test', value, {'seen_once': True, 'source_fresh': True,
                                              'nasa_last_seen': datetime.now(timezone.utc).isoformat()})
    with patch.object(entity, 'async_get_last_state', AsyncMock(return_value=restored)), \
         patch.object(entity, 'async_write_ha_state'):
        await entity.async_added_to_hass()
        assert not entity.available
        assert entity.extra_state_attributes['source_fresh'] is False
        co.data[platform][key].update(value='new-device-value', seen_once=True)
        await entity.async_added_to_hass()
        assert co.data[platform][key]['value'] == 'new-device-value'
    await entity.async_will_remove_from_hass()


async def test_entity_and_service_report_failed_write(co, hass):
    key = co.processor._normalize_name(CURVE)
    entity = EHSSentinelNumber(co, key, nasa_name=CURVE)
    co.data['number'][key]['seen_once'] = True
    co.producer.write_request = AsyncMock(return_value=False)
    with pytest.raises(HomeAssistantError, match='not confirmed'):
        await entity.async_set_native_value(1)
    hass.data['ehs_sentinel'] = {'test': co}
    call = MagicMock(hass=hass, data={'nasa_key': CURVE, 'nasa_value': '1'})
    with pytest.raises(ServiceValidationError, match='not confirmed'):
        await async_send_signal_service(call)


async def test_concurrent_requests_cannot_replace_confirmation_events(co, no_pacing):
    seen = []
    async def confirm():
        for name, info in list(co._write_confirmations.items()):
            seen.append(name)
            co.confirm_write(name, info['value'], receipt(co, name))
    co.producer.writer.drain.side_effect = confirm
    results = await asyncio.gather(
        co.producer.write_request(CURVE, '1', read_request_after=True),
        co.producer.write_request(DHW, '50', read_request_after=True))
    assert results == [True, True]
    assert seen == [CURVE, DHW]
    assert not co._write_confirmations


async def test_read_success_requires_actual_event(co, no_pacing):
    async def confirm():
        co.confirm_read(CURVE, receipt(co))
    co.producer.writer.drain.side_effect = confirm
    assert await co.producer.read_request([CURVE], retry_mode=True)
    assert co.producer.writer.write.call_count == 1
    assert not co._read_confirmations


async def test_stale_source_and_wrong_destination_send_nothing(co):
    assert not await co.producer.write_request(CURVE, '1', read_request_after=True, dest_address=99)
    co.source_evidence.receipts.clear()
    assert not await co.producer.write_request(CURVE, '1', read_request_after=True)
    co.producer.writer.write.assert_not_called()


@pytest.mark.parametrize('cls,platform,name,method,args', [
    (EHSSentinelNumber, 'number', CURVE, 'async_set_native_value', (1,)),
    (EHSSentinelSelect, 'select', 'NASA_DHW_OPMODE', 'async_select_option', ('Eco',)),
    (EHSSentinelSwitch, 'switch', 'NASA_DHW_POWER', 'async_turn_on', ()),
    (EHSSentinelSwitch, 'switch', 'NASA_DHW_POWER', 'async_turn_off', ()),
])
async def test_all_writable_platforms_propagate_failed_ack(co, cls, platform, name, method, args):
    key = co.processor._normalize_name(name)
    co.data[platform][key].update(value=0, seen_once=True)
    entity = cls(co, key, nasa_name=name)
    co.producer.write_request = AsyncMock(return_value=False)
    with pytest.raises(HomeAssistantError, match='not confirmed'):
        await getattr(entity, method)(*args)
    assert co.data[platform][key]['value'] == 0


async def test_import_stops_at_first_failed_field(hass, co, tmp_path):
    hass.config.config_dir = str(tmp_path)
    directory = tmp_path / 'www/ehs_sentinel/logs'
    directory.mkdir(parents=True)
    keys = [k for k, meta in co.nasa_repo.items() if '_FSV_' in k and meta['hass_opts']['writable']][:3]
    (directory / 'test.yaml').write_text(yaml.safe_dump(dict.fromkeys(keys, 'ON')))
    hass.data['ehs_sentinel'] = {'test': co}
    co.producer.write_request = AsyncMock(side_effect=[True, False, True])
    with pytest.raises(ServiceValidationError, match='earlier fields may have changed'):
        await async_import_fsv_file_service(MagicMock(hass=hass, data={'file_name': 'test.yaml'}))
    assert co.producer.write_request.await_count == 2


async def test_real_decoded_device_readback_confirms_off_value(co, no_pacing):
    name = 'NASA_DHW_POWER'
    async def respond():
        packet = co.producer._build_default_request_packet()
        packet.set_packet_source_address_class(AddressClassEnum.Indoor)
        packet.set_packet_source_channel(0)
        packet.set_packet_source_address(1)
        packet.set_packet_data_type(DataType.Resposne)
        packet.set_packet_messages([co.producer._build_message(name, 0)])
        await co.process_packet(packet.to_raw(), receipt(co, name))
    co.producer.writer.drain.side_effect = respond
    assert await co.producer.write_request(name, 'OFF', read_request_after=True)
    key = co.processor._normalize_name(name)
    assert co.data['switch'][key]['value'] == 'OFF'


async def test_disconnect_publishes_unavailable_and_timer_detects_expiry(co):
    key = co.processor._normalize_name(CURVE)
    entity = EHSSentinelNumber(co, key, nasa_name=CURVE)
    entity.hass = co.hass
    co.data['number'][key].update(seen_once=True, _entity=entity)
    assert entity.available
    with patch.object(entity, 'async_write_ha_state') as publish:
        clock, stamp = SourceEvidence.clock()
        co.source_evidence.receipts[CURVE] = (clock - 901, stamp)
        co._publish_freshness()
        assert not entity.available
        publish.assert_called_once()
        co.set_transport(False)
        assert not entity.available
        assert not entity.extra_state_attributes['source_fresh']


async def test_real_freshness_timer_publishes_on_event_loop_and_unsubscribes(co):
    """Exercise HA's real job dispatch, not a direct timer-method call."""
    key = co.processor._normalize_name(CURVE)
    entity = EHSSentinelNumber(co, key, nasa_name=CURVE)
    entity.hass = co.hass
    co.data['number'][key].update(seen_once=True, _entity=entity)
    publications = []
    loop_thread = threading.get_ident()

    def publish():
        publications.append((threading.get_ident(), entity.available))

    async def idle():
        await asyncio.Event().wait()

    with (patch.object(co, 'setup_packet_logger', AsyncMock(return_value=None)),
          patch.object(co, '_tcp_loop', idle),
          patch.object(co, '_packet_worker', idle),
          patch.object(entity, 'async_write_ha_state', publish)):
        await co.start_ehs_sentinel()
        try:
            clock, stamp = SourceEvidence.clock()
            co.source_evidence.receipts[CURVE] = (clock - 901, stamp)
            async_fire_time_changed(co.hass, datetime.now(timezone.utc) + timedelta(seconds=16))
            await co.hass.async_block_till_done(wait_background_tasks=True)
            assert publications == [(loop_thread, False)]
            publications.clear()
            async_fire_time_changed(co.hass, datetime.now(timezone.utc) + timedelta(seconds=16))
            await co.hass.async_block_till_done(wait_background_tasks=True)
            assert publications == [(loop_thread, False)]
        finally:
            await co.stop()
        publications.clear()
        async_fire_time_changed(co.hass, datetime.now(timezone.utc) + timedelta(seconds=16))
        await co.hass.async_block_till_done(wait_background_tasks=True)
        assert publications == []
        assert co._freshness_unsub is None


async def test_packet_workers_do_not_publish_in_reverse_order(co):
    first_entered, release = asyncio.Event(), asyncio.Event()
    order = []
    async def process(_buffer, info):
        if info['sequence'] == 1:
            first_entered.set()
            await release.wait()
        order.append(info['sequence'])
    with patch.object(co, '_process_packet', process):
        first = asyncio.create_task(co.process_packet(b'', {'sequence': 1}))
        await first_entered.wait()
        second = asyncio.create_task(co.process_packet(b'', {'sequence': 2}))
        await asyncio.sleep(0)
        assert order == []
        release.set()
        await asyncio.gather(first, second)
    assert order == [1, 2]


@pytest.mark.parametrize('first_result', [False, RuntimeError('temporary request error')])
async def test_control_refresh_recovers_and_does_not_starve_power(co, first_result):
    co.producer.read_request = AsyncMock(side_effect=[first_result, True, True, True])
    cycles = 0
    async def next_cycle(seconds):
        nonlocal cycles
        assert seconds == 300
        cycles += 1
        if cycles == 2:
            co.running = False
    with patch('custom_components.ehs_sentinel.coordinator.asyncio.sleep', next_cycle):
        await co._poll_control_sources()
    assert cycles == 2
    calls = co.producer.read_request.await_args_list
    assert len(calls) == 4
    for call in (calls[1], calls[3]):
        assert 'NASA_OUTDOOR_CONTROL_WATTMETER_ALL_UNIT' in call.args[0]
    assert all(call.kwargs['retry_mode'] for call in calls)


async def test_control_refresh_honours_shutdown(co):
    co.producer.read_request = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await co._poll_control_sources()
    assert co.producer.read_request.await_count == 1


def test_existing_entry_keeps_all_entities_without_implicit_filter(co):
    assert co.only_known_entities is False
    assert co.should_process_nasa_name('ENUM_AD_MULTI_TENANT_NO')
    key = co.processor._normalize_name('ENUM_AD_MULTI_TENANT_NO')
    assert key in co.data['sensor']
    # Preserve the original indoor fault identity; outdoor is an addition.
    assert co.processor._normalize_name('NASA_ERROR_CODE1') in co.data['sensor']
    assert co.processor.search_nasa_table('0x0202', 'Indoor') == 'NASA_ERROR_CODE1'
    assert co.processor.search_nasa_table('0x0202', 'Outdoor') == 'NASA_ERROR_CODE1_OUTDOOR'
    assert co.processor.search_nasa_table('0x0202', 'WiredRemote') is None


def test_explicit_known_only_setup_keeps_heating_measurements(hass, co):
    config = dict(ip='127.0.0.1', port=1234, name='Known only', write_mode=True,
        polling=True, extended_logging=False, diagnostic_logs=False,
        force_refresh=False, only_known_entities=True,
        polling_yaml='fetch_interval: []\ngroups: {}')
    filtered = EHSSentinelCoordinator(hass,
        MockConfigEntry(domain='ehs_sentinel', title='Known only'), config, co.nasa_repo)
    assert filtered.only_known_entities is True
    assert filtered.processor._normalize_name('ENUM_AD_MULTI_TENANT_NO') not in filtered.data['sensor']
    for name in ['NASA_INDOOR_DHW_CURRENT_TEMP', 'NASA_INDOOR_WATER_IN_TEMP',
                 'NASA_INDOOR_WATER_OUT_TEMP', 'NASA_OUTDOOR_OUT_TEMP',
                 'NASA_OUTDOOR_CONTROL_WATTMETER_ALL_UNIT']:
        assert filtered.processor._normalize_name(name) in filtered.data['sensor']
        assert filtered.should_process_nasa_name(name)
    filtered.producer.writer = None


async def test_added_fsv_pump_enum_decodes_without_command_or_identity_change(co):
    name = 'ENUM_IN_FSV_4051'
    value = await co.determine_value(bytes([3]), name, 0)
    assert value == '70%'
    assert '70%' in co.nasa_repo[name]['hass_opts']['platform']['options']
    co.producer.writer.write.assert_not_called()


@pytest.mark.parametrize('source,name,value', [
    (AddressClassEnum.Indoor, 'NASA_ERROR_CODE1', 101),
    (AddressClassEnum.Outdoor, 'NASA_ERROR_CODE1_OUTDOOR', 202),
])
async def test_fault_packets_route_to_separate_sources_with_fresh_receipts(co, source, name, value):
    packet = co.producer._build_default_request_packet()
    packet.set_packet_source_address_class(source)
    packet.set_packet_source_channel(0)
    packet.set_packet_source_address(1 if source == AddressClassEnum.Indoor else 0)
    packet.set_packet_data_type(DataType.Notification)
    packet.set_packet_messages([co.producer._build_message(name, value)])
    await co.process_packet(packet.to_raw(), receipt(co, name))
    assert co.is_message_fresh(name)
    assert co.data['sensor'][co.processor._normalize_name(name)]['value'] == value
    other = 'NASA_ERROR_CODE1' if source == AddressClassEnum.Outdoor else 'NASA_ERROR_CODE1_OUTDOOR'
    assert not co.is_message_fresh(other)
    assert co.producer.writer.write.call_count == 0


async def test_invalid_outdoor_fault_is_not_value_freshness_or_ack(co):
    name = 'NASA_ERROR_CODE1_OUTDOOR'
    event = co.create_read_confirmation(name)
    key = co.processor._normalize_name(name)
    original = dict(co.data['sensor'][key])
    packet = co.producer._build_default_request_packet()
    packet.set_packet_source_address_class(AddressClassEnum.Outdoor)
    packet.set_packet_source_channel(0)
    packet.set_packet_source_address(0)
    packet.set_packet_data_type(DataType.Resposne)
    packet.set_packet_messages([co.producer._build_message(name, -1)])
    await co.process_packet(packet.to_raw(), receipt(co, name))
    assert not event.is_set()
    assert not co.is_message_fresh(name)
    assert co.data['sensor'][key] == original
    co._read_confirmations.clear()


@pytest.mark.parametrize('kind', ['missing', 'old', 'epoch', 'source', 'ack', 'valid'])
async def test_filtered_entity_still_requires_valid_command_receipt(co, kind):
    co.only_known_entities = True
    co.nasa_repo[CURVE]['hass_opts']['known'] = False
    event = co.create_write_confirmation(CURVE, 1)
    info = receipt(co)
    if kind == 'missing':
        info = None
    elif kind == 'old':
        info['received'] = -1
    elif kind == 'epoch':
        info['epoch'] = -1
    elif kind == 'source':
        info['source'] = (16, 0, 0)
    elif kind == 'ack':
        info['data_type'] = DataType.Ack
    original = dict(co.data['number'][co.processor._normalize_name(CURVE)])
    await co.processor.protocol_message(CURVE, 1, info)
    assert event.is_set() is (kind == 'valid')
    assert co.data['number'][co.processor._normalize_name(CURVE)] == original
    co._write_confirmations.clear()


@pytest.mark.parametrize('raw', ['', '[', '[]', '42', 'groups: [bad]',
    'groups: {FSV: 4}', 'groups: {FSV: [4]}', 'fetch_interval: 4',
    'fetch_interval: [4]', 'fetch_interval: [{enable: true}]',
    'fetch_interval: [{enable: true, name: fsv, schedule: 0s}]',
    'fetch_interval: [{enable: true, name: fsv, schedule: bad}]'])
def test_invalid_polling_yaml_is_bounded_and_does_not_change_write_mode(co, raw):
    assert co._parse_polling_yaml(raw) == {}
    assert co.writemode is True


def test_null_polling_sections_normalize_to_safe_empty_shapes(co):
    assert co._parse_polling_yaml('groups: null\nfetch_interval: null') == {
        'groups': {}, 'fetch_interval': []}


async def test_polling_off_does_not_request_configured_fsv_fields(co):
    name = 'ENUM_IN_FSV_3011'
    co.polling = False
    co.polling_yaml = {'groups': {'FSV': [name]}, 'fetch_interval': []}
    co.producer.read_request = AsyncMock(return_value=True)
    await co.request_all_writable_entities()
    requested = co.producer.read_request.await_args.args[0]
    assert name not in requested
    assert CURVE in requested
    co.producer.writer.write.assert_not_called()


@pytest.mark.parametrize('cls,platform,name', [
    (EHSSentinelSensor, 'sensor', 'NASA_INDOOR_DHW_CURRENT_TEMP'),
    (EHSSentinelNumber, 'number', DHW),
    (EHSSentinelSelect, 'select', 'NASA_DHW_OPMODE'),
    (EHSSentinelSwitch, 'switch', 'NASA_DHW_POWER'),
    (EHSSentinelBinarySensor, 'binary_sensor', 'NASA_DHW_POWER'),
])
def test_first_value_enables_new_entity_default_without_changing_identity(co, cls, platform, name):
    key = co.processor._normalize_name(name)
    data = co.data.setdefault(platform, {}).setdefault(key, {})
    data['seen_once'] = False
    before = cls(co, key, nasa_name=name)
    assert before.entity_registry_enabled_default is False
    data['seen_once'] = True
    after = cls(co, key, nasa_name=name)
    assert after.entity_registry_enabled_default is True
    assert after.unique_id == before.unique_id


async def test_registry_filter_never_deletes_entries_or_enables_user_disabled(hass, co):
    from homeassistant.helpers import entity_registry as er
    from custom_components.ehs_sentinel import _sync_registry_entities_for_entry
    co.config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    records = []
    for unique, disabled in [('unknown', None), ('user', er.RegistryEntryDisabler.USER),
                             ('unseen', er.RegistryEntryDisabler.INTEGRATION)]:
        records.append(registry.async_get_or_create('sensor', 'ehs_sentinel', unique,
            config_entry=co.config_entry, disabled_by=disabled))
    co.only_known_entities = True
    await _sync_registry_entities_for_entry(hass, co.config_entry, co)
    for original in records:
        assert registry.async_get(original.entity_id).disabled_by == original.disabled_by


@pytest.mark.parametrize('disabled', [None, 'user', 'integration'])
async def test_first_live_value_respects_registry_disable_owner(hass, co, disabled):
    from homeassistant.helpers import entity_registry as er
    co.config_entry.add_to_hass(hass)
    name = 'NASA_INDOOR_DHW_CURRENT_TEMP'
    key = co.processor._normalize_name(name)
    entity = EHSSentinelSensor(co, key, nasa_name=name)
    registry = er.async_get(hass)
    record = registry.async_get_or_create('sensor', 'ehs_sentinel', entity.unique_id,
        config_entry=co.config_entry,
        disabled_by=er.RegistryEntryDisabler(disabled) if disabled else None)
    entity.entity_id = record.entity_id
    co.data['sensor'][key]['_entity'] = entity
    adder = MagicMock()
    co.register_entity_adder('sensor', adder, EHSSentinelSensor)
    await co.processor.protocol_message(name, 45.0, receipt(co, name))
    assert registry.async_get(record.entity_id).disabled_by == (
        er.RegistryEntryDisabler.USER if disabled == 'user' else None)
    assert adder.call_count == (1 if disabled == 'integration' else 0)
    await co.processor.protocol_message(name, 46.0, receipt(co, name))
    assert adder.call_count == (1 if disabled == 'integration' else 0)


async def test_repeated_decode_errors_are_throttled_and_do_not_refresh(co, caplog):
    packet = co.producer._build_default_request_packet()
    packet.set_packet_source_address_class(AddressClassEnum.Indoor)
    packet.set_packet_source_channel(0)
    packet.set_packet_source_address(1)
    packet.set_packet_data_type(DataType.Notification)
    packet.set_packet_messages([co.producer._build_message(CURVE, 10)])
    co.source_evidence.receipts.clear()
    with patch.object(co, 'determine_value', AsyncMock(side_effect=ValueError('bad value'))):
        for _ in range(11):
            await co.process_packet(packet.to_raw(), receipt(co))
    assert co.processor.determine_value_store[CURVE] == 11
    assert len([r for r in caplog.records if 'Error determining value' in r.message]) == 2
    assert not co.is_message_fresh(CURVE)


async def test_real_entity_platform_enables_first_receipt_and_preserves_id(hass, co):
    import logging
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_platform import EntityPlatform
    co.config_entry.add_to_hass(hass)
    name = 'NASA_INDOOR_DHW_CURRENT_TEMP'
    key = co.processor._normalize_name(name)
    entity = EHSSentinelSensor(co, key, nasa_name=name)
    co.data['sensor'][key]['_entity'] = entity
    registry = er.async_get(hass)
    record = registry.async_get_or_create('sensor', 'ehs_sentinel', entity.unique_id,
        config_entry=co.config_entry, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
    component = EntityPlatform(hass=hass, logger=logging.getLogger(__name__),
        domain='sensor', platform_name='ehs_sentinel', platform=None,
        scan_interval=timedelta(seconds=30), entity_namespace=None)
    component.config_entry = co.config_entry
    await component.async_add_entities([entity])
    assert entity.entity_id == record.entity_id
    assert hass.states.get(record.entity_id) is None
    def add(entities):
        hass.async_create_task(component.async_add_entities(entities))
    co.register_entity_adder('sensor', add, EHSSentinelSensor)
    packet = co.producer._build_default_request_packet()
    packet.set_packet_source_address_class(AddressClassEnum.Indoor)
    packet.set_packet_source_channel(0)
    packet.set_packet_source_address(1)
    packet.set_packet_data_type(DataType.Notification)
    packet.set_packet_messages([co.producer._build_message(name, 450)])
    await co.process_packet(packet.to_raw(), receipt(co, name))
    await hass.async_block_till_done()
    assert registry.async_get(record.entity_id).disabled_by is None
    assert hass.states.get(record.entity_id).state == '45.0'
    assert hass.states.get(record.entity_id).attributes['source_fresh'] is True
    await component.async_reset()


async def test_register_read_route_is_used_and_expects_that_device_to_answer(co, no_pacing):
    name = 'ENUM_IN_CHILLLER_SETTING_SILENT_LEVEL'
    outdoor = (co.outdoor_address['class'], co.outdoor_address['channel'], co.outdoor_address['address'])
    assert co.expected_source(name) == outdoor
    sent = []
    co.producer._write_packet_to_serial = AsyncMock(side_effect=sent.append)
    assert await co.producer.read_request([name])
    assert [(p.packet_dest_address_class.value, p.packet_dest_channel, p.packet_dest_address)
            for p in sent] == [outdoor]


async def test_restored_total_survives_restart_without_becoming_evidence(hass, co):
    """A total that was unavailable at shutdown comes back from HA's stored native value."""
    import logging
    from homeassistant.helpers.entity_component import EntityComponent

    name = 'NASA_EHSSENTINEL_TOTAL_CONSUMED_POWER_HEAT_MODE'
    co.source_evidence.receipts.clear()
    key = co.processor._normalize_name(name)
    co.data.setdefault('sensor', {})[key] = {'value': None, 'seen_once': False}
    entity = EHSSentinelSensor(co, key, nasa_name=name)
    entity.entity_id = 'sensor.restored_total'
    entity._attr_entity_registry_enabled_default = True
    mock_restore_cache_with_extra_data(hass, [(
        State('sensor.restored_total', 'unavailable'),
        {'native_value': 1234.5, 'native_unit_of_measurement': entity.native_unit_of_measurement},
    )])
    component = EntityComponent(logging.getLogger(__name__), 'sensor', hass)
    await component.async_add_entities([entity])
    assert entity.native_value == 1234.5
    assert hass.states.get(entity.entity_id).state == 'unavailable'
    await component.async_remove_entity(entity.entity_id)
