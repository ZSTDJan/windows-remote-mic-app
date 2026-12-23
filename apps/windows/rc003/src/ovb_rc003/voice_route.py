"""Choose the active transcription route without starting a provider."""

from .voice_program_manager import VOICE_PROGRAM_DOUBAO_IME


def uses_local(settings):
    """Legacy route switch. The model route bypasses the IME even for online ASR."""
    return settings.get("local_transcription_enabled") is True


def uses_doubao_ime(settings):
    # The previously selected IME stays configured while using a local model.
    return (not uses_local(settings)
            and settings.get("voice_program", {}).get("provider") == VOICE_PROGRAM_DOUBAO_IME)
