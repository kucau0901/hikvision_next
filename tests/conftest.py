"""Fixtures for testing."""

import asyncio
import json
import httpx
import pytest
import respx
import xmltodict
from custom_components.hikvision_next.const import (
    CONF_ALARM_SERVER_HOST,
    CONF_CONTROLS_ONLY,
    CONF_SET_ALARM_SERVER,
    DOMAIN,
    RTSP_PORT_FORCED,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from pytest_homeassistant_custom_component.common import MockConfigEntry
from custom_components.hikvision_next.isapi import ISAPIClient
from homeassistant.core import HomeAssistant

TEST_HOST_IP = "1.0.0.255"
TEST_HOST = f"http://{TEST_HOST_IP}"
TEST_CLIENT = {
    CONF_HOST: TEST_HOST,
    CONF_USERNAME: "u1",
    CONF_PASSWORD: "***"
}

TEST_CONFIG = {
    **TEST_CLIENT,
    CONF_VERIFY_SSL: True,
    CONF_CONTROLS_ONLY: False,
    CONF_SET_ALARM_SERVER: False,
    CONF_ALARM_SERVER_HOST: "",
}
TEST_CONFIG_CONTROLS_ONLY = {**TEST_CONFIG, CONF_CONTROLS_ONLY: True}
TEST_CONFIG_WITH_ALARM_SERVER = {
    **TEST_CLIENT,
    CONF_VERIFY_SSL: True,
    CONF_SET_ALARM_SERVER: True,
    CONF_ALARM_SERVER_HOST: "http://1.0.0.11:8123",
}
TEST_CONFIG_OUTSIDE_NETWORK = {
    **TEST_CONFIG,
    CONF_HOST: "https://address.domain",
    RTSP_PORT_FORCED: 5151,
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def mock_config_entry(request) -> MockConfigEntry:
    """Return the default mocked config entry."""

    config = getattr(request, "param", TEST_CONFIG)
    return MockConfigEntry(
        domain=DOMAIN,
        data=config,
        version=3
    )


def load_fixture(path, file):
    with open(f"tests/fixtures/{path}/{file}.xml", "r") as f:
        return f.read()


def mock_endpoint(endpoint, file=None, status_code=200):
    """Mock ISAPI endpoint."""

    url = f"{TEST_HOST}/ISAPI/{endpoint}"
    path = f"ISAPI/{endpoint.replace('/', '.')}"
    if not file:
        return respx.get(url).respond(status_code=status_code)
    return respx.get(url).respond(text=load_fixture(path, file))


def mock_device_endpoints(model, device_url=TEST_HOST):
    """Mock all ISAPI requests used for device initialization."""

    f = open(f"tests/fixtures/devices/{model}.json", "r")
    diagnostics = json.load(f)
    f.close()
    for endpoint, data in diagnostics["data"]["ISAPI"].items():
        url = f"{device_url}/ISAPI/{endpoint}"
        if status_code := data.get("status_code"):
            respx.get(url).respond(status_code=status_code)
        elif response := data.get("response"):
            xml = xmltodict.unparse(response)
            respx.get(url).respond(text=xml)


@pytest.fixture
def mock_isapi(respx_mock, request):
    """Mock ISAPI instance."""

    device_url = getattr(request, "param", TEST_HOST)
    digest_header = 'Digest realm="testrealm", qop="auth", nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", opaque="799d5"'
    respx.get(f"{device_url}/ISAPI/System/deviceInfo").respond(
        status_code=401, headers={"WWW-Authenticate": digest_header}
    )
    isapi = ISAPIClient(**TEST_CLIENT)
    return isapi


@pytest.fixture
def mock_isapi_device(respx_mock, request, mock_isapi):
    """Mock all device ISAPI requests."""

    model = request.param
    device_url = TEST_HOST
    if len(request.param) == 2:
        model = request.param[0]
        device_url = request.param[1]
    mock_device_endpoints(model, device_url)
    return mock_isapi


@pytest.fixture
async def init_integration(respx_mock, request, mock_isapi, hass: HomeAssistant, mock_config_entry: MockConfigEntry):
    """
    Mock integration in device context.

    :param request: model or (model, skip_setup)
        model - fixtures/devices subfolder
        skip_setup - default False, if True skips setup of the integration
    """

    model = request.param
    skip_setup = False
    if len(request.param) == 2:
        model = request.param[0]
        skip_setup = request.param[1]

    mock_device_endpoints(model, mock_config_entry.data[CONF_HOST])

    mock_config_entry.add_to_hass(hass)

    if not skip_setup:
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        unique_id = None
        if mock_config_entry.state.value == 'loaded':
            unique_id = mock_config_entry.runtime_data.device_info.serial_no
        hass.config_entries.async_update_entry(
            mock_config_entry,
            data={**mock_config_entry.data},
            title=model,
            unique_id=unique_id,
        )

    return mock_config_entry


@pytest.fixture
async def init_multi_device_integration(respx_mock, request, mock_isapi, hass: HomeAssistant):

    devices = request.param
    config_entries = []
    for device in devices:
        config_entry = MockConfigEntry(
            domain=DOMAIN,
            data=device['config'],
            version=3
        )
        model = device['model']
        mock_device_endpoints(model, device['config'][CONF_HOST])
        config_entry.add_to_hass(hass)

        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        unique_id = None
        if config_entry.state.value == 'loaded':
            unique_id = config_entry.runtime_data.device_info.serial_no
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data},
            title=model,
            unique_id=unique_id,
        )

        config_entries.append(config_entry)

    return config_entries


class Speaker:
    """The two-way audio channel of a device, which remembers its codec."""

    def __init__(self) -> None:
        """Initialize."""
        url = f"{TEST_HOST}/ISAPI/System/TwoWayAudio/channels"
        self.codec = self.reported = "G.722.1"
        self.takes_codec = True
        self.reports_codec = True
        self.delay = 0
        respx.get(url).mock(side_effect=lambda _: self.answer("<TwoWayAudioChannelList>{}</TwoWayAudioChannelList>"))
        respx.get(f"{url}/1").mock(side_effect=lambda _: self.answer("{}"))
        respx.put(f"{url}/1").mock(side_effect=self.write)
        self.open = respx.put(f"{url}/1/open").respond(text="<ResponseStatus/>")
        self.close = respx.put(f"{url}/1/close").respond(text="<ResponseStatus/>")
        self.listen = respx.get(f"{url}/1/audioData").mock(side_effect=lambda _: httpx.Response(200, content=self.sound()))

    def answer(self, page: str) -> httpx.Response:
        """Describe the channel."""
        codec = f"<audioCompressionType>{self.reported}</audioCompressionType>"
        channel = f"<TwoWayAudioChannel><id>1</id><enabled>false</enabled>{codec}</TwoWayAudioChannel>"
        return httpx.Response(200, text=page.format(channel))

    def write(self, request: httpx.Request) -> httpx.Response:
        """Take another codec."""
        if self.takes_codec:
            self.codec = xmltodict.parse(request.content)["TwoWayAudioChannel"]["audioCompressionType"]
            if self.reports_codec:
                self.reported = self.codec
        return httpx.Response(200, text="<ResponseStatus/>")

    async def sound(self):
        """Send what the microphone hears, for ever: a block every 40 ms, late ones together."""
        now = asyncio.get_running_loop().time
        start, sent = now(), 0
        while True:
            await asyncio.sleep(self.delay or 0.04)
            self.delay = 0
            blocks = int((now() - start) / 0.04)
            yield bytes((blocks - sent) * (320 if self.codec.startswith("G.711") else 80))
            sent = blocks


@pytest.fixture
def speaker(respx_mock) -> Speaker:
    """Give the device a speaker. Has to come before init_integration."""
    return Speaker()
