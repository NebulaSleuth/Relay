; SPDX-License-Identifier: GPL-3.0-or-later
; Copyright (C) 2026 Michael Hartman
;
; relaymgr.s - the relay manager on its own: RELAYMGR.PRG, LOAD and RUN (or
; start it from the Ultimate's file browser). Also the example of including
; relaymgr.inc in a game: set what to change, include it, jsr rm::run.

.segment "LOADADDR"
        .word $0801
.segment "CODE"
        .word @next, 10                 ; 10 SYS2061
        .byte $9E, "2061", 0
@next:  .word 0
start:  jsr rm::run
        lda #$93                        ; back to BASIC: the screen cleared,
        jmp $FFD2                       ; through the KERNAL (CHROUT)

        .include "relaymgr.inc"
