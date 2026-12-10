"""Background speech dropped, error responses not read aloud (review of the
exchanges of 2 to 9/12: TV heard after false wake words kept the agent busy
about 30 s each; "API error: … Context size has been exceeded" was read).

Run from wyoming-vban-satellite/:  python3 -m unittest discover tests
"""

import asyncio
import unittest

from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.tts import Synthesize

import test_followup  # (not its class by name: the loader would run its tests here)
from wyoming_vban.satellite import (
    ERROR_NOTES,
    AGENT_ERROR,
    Cue,
    FollowupSettings,
    count_words,
    is_filler,
)

TV = ("Elle, eh bien, dans cette situation, il y a un débat actuellement sur ce que "
      "ça veut dire. En effet, un certain nombre de juristes estiment que dans cette "
      "situation, eh bien, elle pourrait légalement de nouveau être condamnée.")


class HelpersTest(unittest.TestCase):
    def test_count_words(self) -> None:
        self.assertEqual(count_words("Allume la lumière de l'entrée à 5 %."), 7)
        self.assertGreater(count_words(TV), 25)

    def test_fillers(self) -> None:
        for text in ("Oui.", "Si.", "Hum.", "Ouais.", "Allez-y.", "D'accord.", "Ah bon ?",
                     "Oui, oui.", "Merci."):
            self.assertTrue(is_filler(text), text)
        for text in ("", "Stop.", "La télé.", "Allume la lumière.", "Oui, allume la télé.",
                     "Je vais vous faire passer.", "Quelle heure est-il ?"):
            self.assertFalse(is_filler(text), text)

    def test_agent_errors(self) -> None:
        for text in (
            'API error: Engine protocol predict stream returned an error: {"code":500}',
            "Error talking to API: Request timed out.",
            "Unexpected error during intent recognition",
        ):
            self.assertTrue(AGENT_ERROR.search(text), text)
        for text in ("C'est fait.", "Il y a une erreur dans ta liste ?", "."):
            self.assertFalse(AGENT_ERROR.search(text), text)


class BackgroundSpeechTest(test_followup.FollowupTest):
    followup = FollowupSettings(enabled=True, beep=False, timeout_s=0.5, background_words=25)

    async def test_long_transcript_dropped_and_reconnects(self) -> None:
        await self.next_run()
        with self.assertLogs("wyoming_vban.satellite", "INFO") as logs:
            await self.ha.write_event(Transcript(text=TV).event())
            self.assertTrue(await self.connection_closed(timeout=3))
        self.assertTrue(any("Background speech (" in line for line in logs.output), logs.output)
        await asyncio.sleep(0.1)
        event_type, data = self.publisher.events[-1]
        self.assertEqual(event_type, "jarvis_echange")
        self.assertEqual(data["response"], "")
        self.assertEqual(data["ignored"], "background_speech")
        await self.reconnect()
        self.assertEqual((await self.next_run()).start_stage, "wake")

    async def test_filler_alone_dropped(self) -> None:
        await self.next_run()
        with self.assertLogs("wyoming_vban.satellite", "INFO") as logs:
            await self.ha.write_event(Transcript(text="Oui.").event())
            self.assertTrue(await self.connection_closed(timeout=3))
        self.assertTrue(any("Background speech ('Oui.' alone)" in line
                            for line in logs.output), logs.output)

    async def test_short_request_answered(self) -> None:
        await self.next_run()
        await self.respond("C'est fait.", transcript="Allume la lumière du salon.")
        self.assertEqual((await self.next_run()).start_stage, "wake")
        self.assertNotIn("ignored", self.publisher.events[-1][1])

    async def test_off_when_zero(self) -> None:
        self.enterContext(unittest.mock.patch.object(self.followup, "background_words", 0))
        await self.next_run()
        await self.respond(".", transcript=TV)
        self.assertEqual((await self.next_run()).start_stage, "wake")
        self.assertNotIn("ignored", self.publisher.events[-1][1])

    async def test_error_response_replaced_by_the_error_sound(self) -> None:
        await self.next_run()
        error = 'API error: {"code":500,"message":"Context size has been exceeded."}'
        with self.assertLogs("wyoming_vban.satellite", "WARNING") as logs:
            await self.ha.write_event(Transcript(text="Quelle heure est-il ?").event())
            await self.ha.write_event(Synthesize(text=error).event())
            await self.ha.write_event(AudioStart(rate=22050, width=2, channels=1).event())
            await self.ha.write_event(
                AudioChunk(rate=22050, width=2, channels=1, audio=bytes(44100)).event())
            await self.ha.write_event(AudioStop().event())
            await self.next_run()
        self.assertTrue(any("Error response not read aloud" in l for l in logs.output))
        # Only the error sound went out, not the error's audio
        self.assertEqual(self.sender.sent, [len(Cue.tones(ERROR_NOTES, 0.3).pcm)])
        self.assertEqual(self.publisher.events[-1][1]["response"], error)


if __name__ == "__main__":
    unittest.main()
