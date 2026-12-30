"""Chromecast identities and input layouts. No Windows or device access."""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType


CLASSIC_NAME = "Chromecast Remote"
GOOGLE_TV_NAME = "Google TV Remote"
PAIRED_NAMES = (CLASSIC_NAME.casefold(), GOOGLE_TV_NAME.casefold())

PNP = re.compile(r"(?:dev_vid&[0-9a-f]{2}|vid_)([0-9a-f]{4})(?:_pid&|&pid_)([0-9a-f]{4})(?:_rev&|&rev_)([0-9a-f]{4})", re.I)
CLASSIC_FAMILY = (0x18D1, 0x9450)
CLASSIC_VOICE_CODEC = 2
GOOGLE_TV_VOICE_CODEC = 1


@dataclass(frozen=True)
class ClassicModel:
    pnp: tuple[int, int, int]
    tag: str
    vendor_id_source: int
    input_attribute: int
    consumer_input: bool
    padded_quarbor_report: bool
    stop_on_doubao_stall: bool


# D shares A's pairing identity. Its three-byte report is accepted only
# on the explicitly bound keyboard.
A = ClassicModel((*CLASSIC_FAMILY, 0x0110), "a", 1, 0x29,
                 consumer_input=False, padded_quarbor_report=True, stop_on_doubao_stall=False)
B = ClassicModel((*CLASSIC_FAMILY, 0x011B), "b", 2, 0x2B,
                 consumer_input=True, padded_quarbor_report=False, stop_on_doubao_stall=True)
CLASSIC_MODELS = MappingProxyType({model.pnp: model for model in (A, B)})
CLASSIC_BY_TAG = MappingProxyType({model.tag: model for model in CLASSIC_MODELS.values()})

# Only the observed D variant may switch to the standard query after the
# classic one timed out. These declarations never authorize raw ATT input.
D_VOICE_DECLARATIONS = (0x5B, 0x5D, 0x60)
D_VOICE_INFO = MappingProxyType({0x2A24: b"A3", 0x2A26: b"26.5", 0x2A28: b"26.5-GLOBAL"})
D_VOICE_CAPABILITIES = bytes.fromhex("0b0100020300f001001a")


def d_voice_candidate(pnp, evidence):
    return pnp == A.pnp and tuple(evidence.get(k) for k in (
        "tx_handle", "audio_handle", "control_handle")) == D_VOICE_DECLARATIONS


# The old raw ATT path was verified only for A. Do not widen this when
# registering a new layout for the live, device-verified input path.
RAW_ATT_HANDLES = MappingProxyType({A.pnp: A.input_attribute})


def _hid_prefix(source, pnp):
    vid, pid, revision = pnp
    return ("{00001812-0000-1000-8000-00805f9b34fb}"
            f"_dev_vid&{source:02x}{vid:04x}_pid&{pid:04x}_rev&{revision:04x}_")


GOOGLE_TV_HID_PREFIX = _hid_prefix(2, (0x18D1, 0x9451, 0x0105))

# Saved driver bindings can have either Windows source prefix for A and B.
# Only live_input_attribute authorizes input against the exact source.
CLASSIC_KEYBOARD_NODE = re.compile(
    "(?:" + "|".join(re.escape(_hid_prefix(source, model.pnp))
                     for model in (A, B) for source in (1, 2)) + r")[0-9a-f]{12}", re.I,
)
