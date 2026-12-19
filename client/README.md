# The relay manager for C64 games

`relaymgr.inc` is a full screen any C64 game can include (ca65) to let the
player manage their name on the relay:

- see the name, whether it is registered, and its token (16 hex digits,
  also the login for the relay's web pages);
- **CHANGE NAME**: register a name, or rename a registered one (its
  results go with it); `VICX.ID` is written;
- **GAMES AND HIGH SCORES**: the games on the relay, and each one's
  leaderboard, page by page, with the player's own row;
- **RESET MY HISTORY**: remove the player's recorded results in one game
  (`R` on its leaderboard) or in every game (`3` on the first screen).

## Including it

```asm
        RM_PORT = 6465                  ; optional: the built-in relay's port
        RM_ZP = $FB                     ; optional: 4 zero-page bytes (put back)
        RM_SCREEN = $0400               ; optional: the text screen it draws on
        RM_CUSTOM_HOST = 1              ; optional, with:
        .define RM_HOST "relay.example.com"
        .include "relaymgr.inc"

        ...
        jsr rm::run                     ; returns on RUN/STOP
        ; rm::id: VICX.ID now (NAME 8, token 8); rm::idok = 1 when read or written
```

Assemble with ca65's default target (`-t none`), so its strings are ASCII.
The comments at the top of `relaymgr.inc` say what it needs (an Ultimate
with the command interface on, I/O visible, 1 MHz) and what it changes (its
screen and the colour RAM; the VIC-II, CIA and zero page are put back).
It doesn't use the KERNAL and runs with interrupts off. It takes about 5.5 KB.

## On its own

`relaymgr.s` is the manager as a program, `RELAYMGR.PRG`:

    python build.py                 # build/relaymgr.prg

It needs cc65's `ca65` and `ld65`, on the PATH or in the folder
`VICX_CC65` names. Copy the PRG to the Ultimate and run it from the file
browser.

## Testing it

`sim6502.py` is a small C64 (a 6502, the raster line, the keyboard, and an
Ultimate command interface whose network target sends real UDP). The
relay's test `c64_manager` builds the PRG and runs it there against a
relay: `python ../test_relay.py c64_manager`. It hasn't run on a real
Ultimate yet.
