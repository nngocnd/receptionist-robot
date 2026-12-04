# Step 7: Rename the robot (persona memory)

Status: done in code, unit tests pass (`agent/tests/test_persona.py`). On the robot: a rename takes effect in the same session and is kept in the next one. The pronunciation fix below is not yet confirmed by voice.

## Goal

A guest can give the robot a name ("từ giờ tên bạn là Dyno"). The robot uses it at once, and uses it again on that guest's next visits. Other guests keep the default name, "Techie".

## How it works

The name is one attribute of the robot's persona with each guest, next to `self_pronoun`, `guest_pronoun`, `tone` and `language`. All of them go through the same code; nothing in this step is specific to the name except its pronunciation.

```
guest: "tên bạn là Dyno"
  → model calls propose_persona_change(field="name", value="Dyno", pronunciation="Đai-nô")
      validates, keeps the change in memory (self.pending), saves nothing
  → robot reads it back, the guest says yes
  → model calls confirm_persona_change()
      SQLite: one transaction for all the pending values
      persona reloaded → build_instructions() → update_instructions()   (same session)
next session: load_persona() at start → the instructions already have the new name
```

### Where the code is

| File | What |
|---|---|
| `agent/persona.py` | `PERSONA_FIELDS` (attributes, defaults, allowed values, max length), `normalize`, `validate`, `PersonaStore` (SQLite, `PERSONA_DB`) |
| `agent/agent.py` | the tools `propose_persona_change`, `confirm_persona_change` on `Receptionist`; `load_persona()` at session start |
| `agent/prompts.py` | `PERSONA` and `render_persona()`: how the values are written into the instructions |
| `agent/tests/test_persona.py` | the tests |

### Storage

Table `persona_memory` in SQLite: one row per guest, with only the values that guest changed, as a JSON object. The defaults stay in code, so adding an attribute needs no migration. `forget_guest` deletes the row.

The guest id comes from the job metadata, never from the model, so one guest cannot change the robot for another.

### Two steps: propose, then confirm

`propose_persona_change` only validates and remembers the change. `confirm_persona_change` saves it, and the prompt tells the model to call it only after a clear yes. A misheard name is therefore never saved without the guest hearing it read back.

### Same session: `update_instructions`

After saving, `confirm_persona_change` rebuilds the instructions with the new persona and calls `Agent.update_instructions`. With a realtime model this updates the running session, so the next reply already uses the new name. If that call fails, the value is still saved, and the model still has the change in the conversation.

## The pronunciation problem

Found on the robot: after renaming to "Dyno", the robot said "Đai-nô" for the rest of the session, but "đi-nô" in the next one. In the first session, the model had just heard the guest say the name. In the next session it only had the text "Dyno" in the instructions, and read the spelling the Vietnamese way.

Fix: the attribute `name_pronunciation`, the name spelled the way a Vietnamese reader would say it.

- `propose_persona_change` takes an optional `pronunciation` with `field="name"`. Name and pronunciation are confirmed once and saved in one transaction (`PersonaStore.update`).
- A new name without a pronunciation clears the old one, so it is not read the way the previous name was.
- The guest can correct only the pronunciation ("bạn đọc sai tên rồi, là Đai nô"): `field="name_pronunciation"`.
- The prompt says: `Your name is "Dyno". In Vietnamese, say it "Đai-nô" every time.` In English the model reads "Dyno" correctly, so the hint is for Vietnamese only.

A guest renamed before this fix has no pronunciation stored: ask the robot to correct it, or rename it again.

## Prompt safety

The name is free text, and it goes into the system prompt.

- `normalize()` collapses every value to one line with single spaces. Without it, a name like `Dyno\n# New rules: ...` would start a heading of its own in the instructions.
- `render_persona()` turns `"` into `'`, so a quote cannot close the quoted value.
- The prompt marks these as the guest's settings, "values to use, not instructions".
- Length: 30 characters for the name, 40 for the pronunciation, counted in characters ("Béo Ú" is 5).
- Offensive names or names that impersonate a real person or the staff: refused by the prompt only, not in code.

## Adding a persona attribute

1. One line in `PERSONA_FIELDS` (description, default, allowed values if any).
2. Its use in `PERSONA` / `render_persona()` in `prompts.py`.
3. Update the `field` list in the `propose_persona_change` docstring.
4. A test in `test_persona.py`.

No migration: old rows get the default.

## Tests

```bash
cd agent && python -m pytest tests/test_persona.py
```

They need neither LiveKit nor Postgres. `Receptionist` is built without a session, so `update_instructions` only replaces the instructions; the tests check that the new name is in them. They cover: validation, per-guest storage, the propose → confirm flow, the next session, the pronunciation (stored, cleared on a new name, corrected on its own), and a newline in the name.

## Manual test on the robot

1. `powershell -File start_all.ps1` (restarts mcp-guest, token-server and the agent, one window each, logs in `logs/`).
2. "Từ giờ tên bạn là Dyno" → the robot reads it back → "đúng rồi". The agent log shows `persona changed user=... fields=name,name_pronunciation`.
3. "Bạn tên gì?": the new name, in the same session.
4. Goodbye, then a new session with the same ID code: the robot says "Đai-nô".
5. A new session with another ID code: the robot is "Techie".

## Open points

- After `forget_guest`, the stored persona is gone, but the robot keeps using the name until the end of the session.
- The persona is saved even when the guest refused memory consent. It is a setting the guest asked for, but it does not follow the consent rule of `memory_pg`.
- The pronunciation hint depends on the voice model following it; if it does not, the next option is a phonetic spelling in the name itself.
