"""Enroll a team member's voice (Roadmap step 10, Milestone 1). A development tool: never use it
for real guests, who will enroll in a session with their consent (later milestone).

    cd token-server
    python enroll.py --user guest-1 enroll_data/guest-1/a.wav enroll_data/guest-1/b.wav
    python enroll.py --list
    python enroll.py --delete guest-1

The WAV files (16-bit PCM, any rate) together should hold 10-15 s of the person speaking
normally, ideally recorded with the robot's mic (robot-client/record_voice.py). Keep them in
enroll_data/ (git-ignored): a new VOICEID_MODEL means enrolling everyone again from them.
The user id must be the one the guest's memory uses (the same as their ID code's).
Writes to voice_profile in MEMORY_PG_DSN; the profile replaces any earlier one of that user.
"""

import argparse
import asyncio
import os
from pathlib import Path
import sys

import asyncpg
from dotenv import load_dotenv
import numpy as np

import voiceid

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent / ".env")


async def run(args: argparse.Namespace) -> None:
    dsn = os.getenv("MEMORY_PG_DSN", "")
    if not dsn:
        sys.exit("MEMORY_PG_DSN is not set")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)

    async def get_pool():
        return pool

    profiles = voiceid.VoiceProfiles(get_pool)
    try:
        if args.list:
            for p in await profiles.all():
                print(f"{p['user_id']:<20} {p['status']:<8} n={p['n_samples']:<3} {p['model']}  {p['updated_at']:%Y-%m-%d %H:%M}")
            return
        if args.delete:
            n = await profiles.delete(args.delete)
            print(f"deleted {n} profile(s) of {args.delete}")
            return

        spec = os.getenv("VOICEID_MODEL", "")
        if not spec:
            sys.exit("VOICEID_MODEL is not set")
        encoder = voiceid.load_encoder(spec, HERE)
        clips = [voiceid.read_wav(Path(f).read_bytes()) for f in args.files]
        audio = np.concatenate(clips)
        seconds = len(audio) / voiceid.RATE
        if seconds < args.min_s:
            sys.exit(f"only {seconds:.1f} s of audio; record at least {args.min_s:.0f} s")
        embedding, pieces = voiceid.enroll_embedding(encoder, audio)

        # How alike the pieces are: a low number means noise, music or another voice in a file.
        if pieces > 1:
            each = [encoder.embed(c) for c in clips]
            sims = [float(np.dot(e, embedding)) for e in each]
            print("similarity of each file to the profile:", ", ".join(f"{s:.2f}" for s in sims))
        # Who it already resembles: a high score with someone else means trouble ahead.
        for uid, emb in await profiles.active(encoder.name):
            if uid != args.user:
                print(f"  similarity to {uid}: {float(np.dot(embedding, voiceid.normalize(emb))):.3f}")

        await profiles.put(args.user, embedding, encoder.name, pieces)
        print(f"enrolled {args.user}: {seconds:.1f} s, {pieces} piece(s), model {encoder.name}")
    finally:
        await pool.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", help="user id to enroll (the one the guest's memory uses)")
    ap.add_argument("files", nargs="*", help="WAV files of that person speaking")
    ap.add_argument("--min-s", type=float, default=float(os.getenv("VOICEID_ENROLL_MIN_S", "10")))
    ap.add_argument("--list", action="store_true", help="list the stored profiles")
    ap.add_argument("--delete", metavar="USER", help="delete a user's profile")
    args = ap.parse_args()
    if not (args.list or args.delete) and not (args.user and args.files):
        ap.error("give --user and WAV files, or --list, or --delete")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
