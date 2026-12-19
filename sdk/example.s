; SPDX-License-Identifier: GPL-3.0-or-later
; Copyright (C) 2026 Michael Hartman
;
; example.s - DOTS, the smallest whole game on the relay, with relay.inc:
; each player is a digit (1-4) moved by a joystick in either port. It shows
; every part a networked game needs:
;
;   - the lobby: HELLO every half second (the cookie when a CHALLENGE
;     comes), WELCOME, LOBBY, REFUSED;
;   - START, then lockstep: an INPUT every 2 jiffies (33 ms) with the stick and the
;     first step not held; STEPS run in order, every machine the same;
;   - a checksum after every 25th step (a desync is shown);
;   - the end: after DEMO_STEPS steps every machine works out the same
;     RESULT (the winner: the dot furthest right) and sends it until END.
;
; Build (cc65's ca65 and ld65):
;   ca65 -t none -o example.o example.s
;   ld65 -C example.cfg -o example.prg example.o
; DOTS uses one input byte (the stick). Built with -D RELAY_INPUT=2 (or 4) it
; sends that many, the rest $00, and reads rows that wide: a game registered
; with a larger input works the same way.
; Then LOAD"EXAMPLE",8 and RUN on a C64 with an Ultimate, or start it from
; the Ultimate's file browser.
;
; Your game needs its own code (docs/guide.md, section 11): request it on the
; relay's web site or with request.py. While it is pending it plays in
; private groups only, so DEMO_GROUP is set: every player uses the same one.

.ifndef DEMO_STEPS
DEMO_STEPS = 1500                       ; a minute at 25 steps a second
.endif
.ifndef RELAY_INPUT
RELAY_INPUT = 1                         ; input bytes a player a step (relay.inc)
.endif
.if RELAY_INPUT = 1                     ; (relay::ROWSHIFT, known before relay.inc
ROWSHIFT = 2                            ; is included at the end)
.elseif RELAY_INPUT = 2
ROWSHIFT = 3
.else
ROWSHIFT = 4
.endif
.ifndef DEMO_CUSTOM
.define DEMO_GAME "DEMO"                ; your game's code
.define DEMO_GROUP "TEST"               ; "" for quick match (a registered game)
.endif

SCREEN  = $0400
p = $FB                                 ; (relay.inc's 2 bytes: free between its calls)
q = $FD
r = $22                                 ; (BASIC's temporary, free in a program)
COLOUR  = $D800
TOP     = 4                             ; the playfield: rows 4-24
ROWS    = 21

.segment "LOADADDR"
        .word $0801
.segment "CODE"
        .word @next, 10                 ; 10 SYS2061
        .byte $9E, "2061", 0
@next:  .word 0

start:  jsr cls
        ldx #0
        ldy #<s_title
        lda #>s_title
        jsr print
        jsr relay::init
        bcc :+
        ldy #<s_nouci
        lda #>s_nouci
        jmp fail
:       ldx #3                          ; the game and group
:       lda gamecode,x
        sta relay::game,x
        lda groupcode,x
        sta relay::group,x
        dex
        bpl :-
        lda relay::idok                 ; no VICX.ID: a guest
        bne :+
        ldx #7
@g:     lda guest,x
        sta relay::name,x
        lda #0
        sta relay::token,x
        dex
        bpl @g
:       jsr relay::open
        bcc lobby
        ldy #<s_nonet
        lda #>s_nonet
        jmp fail

; --- the lobby -------------------------------------------------------------------
lobby:  ldy #<s_joining
        lda #>s_joining
        jsr status
        lda #0                          ; (HELLO at once)
        sta timer
@loop:  lda timer                       ; HELLO every half second: 30 jiffies
        bne @rd
        jsr relay::hello
        jsr relay::send
        lda #30
        jsr wait
@rd:    jsr elapsed
        jsr relay::recv                 ; (no tick: an empty READ waits 40 ms)
        bne @msg
        jmp @loop
@msg:   lda relay::rx
        cmp #'C'                        ; CHALLENGE: again at once, with the cookie
        bne :+
        lda #0
        sta timer
        beq @loop
:       cmp #'W'
        bne :+
        lda relay::rx + 2
        sta slot
        ldy #<s_lobby
        lda #>s_lobby
        jsr status
        jmp @loop
:       cmp #'L'                        ; LOBBY: who is here, the countdown
        bne :+
        jsr show_lobby
        jmp @loop
:       cmp #'R'
        bne :+
        lda relay::rx + 1
        sta reason
        ldy #<s_refused
        lda #>s_refused
        jmp fail_n
:       cmp #'S'
        bne @loop
        jsr relay::size_ok              ; (START for another input size: the
        bcc play                        ; game is registered with another)
        lda #8
        sta reason
        ldy #<s_refused
        lda #>s_refused
        jmp fail_n
        ; falls into play

; --- the match ----------------------------------------------------------------------
play:   lda relay::rx + 5               ; START: the players, our slot
        sta mask
        lda relay::rx + 8
        sta slot
        ldx #3                          ; the dots' places
:       txa
        asl
        asl
        asl
        asl
        clc
        adc #4
        sta dx,x                        ; 4, 20, 36, 52 -> 4, 20, 36, 12 (mod 40)
        lda #ROWS / 2
        sta dy,x
        dex
        bpl :-
        lda #12
        sta dx + 3
        lda #0
        sta relay::next
        sta relay::next + 1
        sta c25
        sta resulting
        lda #$FF
        sta relay::sumstep
        sta relay::sumstep + 1
        jsr cls
        ldx #0
        ldy #<s_title
        lda #>s_title
        jsr print
        ldy #<s_playing
        lda #>s_playing
        jsr status
        ldx #3
:       jsr draw
        dex
        bpl :-
        lda #0                          ; (INPUT at once)
        sta timer
@loop:  lda timer                       ; INPUT (and RESULT) every 2 jiffies,
        bne @rd                         ; 33 ms: about as often as STEPS come
        lda #$FF                        ; the stick: port 2 ($DC00) and port 1
        sta $DC00                       ; ($DC01), the keyboard deselected
        lda $DC00
        and $DC01
        eor #$FF
        and #$1F
        sta relay::stick
        jsr relay::input
        jsr relay::send
        lda resulting
        beq :+
        jsr relay::result
        jsr relay::send
:       lda #2
        jsr wait
@rd:    jsr elapsed
        jsr relay::recv                 ; (no tick: an empty READ waits 40 ms)
        bne @msg
        jmp @loop
@msg:   lda relay::rx
        cmp #'T'
        bne :+
        jsr steps
        jmp @loop
:       cmp #'D'
        bne :+
        ldy #<s_desync
        lda #>s_desync
        jsr status
        jmp @loop
:       cmp #'E'
        bne @loop
        lda relay::rx + 1
        sta reason
        jsr relay::close
        ldy #<s_end
        lda #>s_end
        jmp fail_n

; The time: the KERNAL's jiffy clock ($A2, 60 a second, kept by its interrupt:
; DOTS starts from BASIC with it on). Not the raster: a READ with nothing
; there waits 40 ms, two frames or more, and the raster cannot say how many
; went by. A game with its own raster interrupt counts frames there instead.
; wait: the timer to run out in A jiffies from now
wait:   sta timer
        lda $A2
        sta jlast
        rts

; elapsed: the jiffies since the last call off the timer (at 0 it stays)
elapsed:
        lda $A2
        tax
        sec
        sbc jlast                       ; how many went by
        stx jlast
        sta jgone
        lda timer
        sec
        sbc jgone
        bcs :+
        lda #0
:       sta timer
        rts

; steps: STEPS in rx: from the first step not held (relay::next) on, each
; run in order; the steps before it skipped
steps:  sec                             ; k = next - first (the low 16 bits)
        lda relay::next
        sbc relay::rx + 1
        sta k
        lda relay::next + 1
        sbc relay::rx + 2
        bne @r                          ; (an old packet, or one from the future)
        lda k
        cmp relay::rx + 3               ; k < count: steps k... are new
        bcs @r
        .repeat ROWSHIFT                ; x ROWLEN (4, 8 or 16: at most 15
        asl                             ; rows of 16)
        .endrepeat
        clc
        adc #5
        tay                             ; rx + 5 + ROWLEN x k: step k's row
@step:  ldx #0
@slot:  lda relay::rx,y                 ; (a slot's first input byte; the rest
        jsr move                        ; DOTS does not use)
        .repeat RELAY_INPUT
        iny
        .endrepeat
        inx
        cpx #4
        bne @slot
        sty ysteps
        jsr after
        ldy ysteps
        inc k
        lda k
        cmp relay::rx + 3
        bcc @step
@r:     rts

; move: slot X's input byte A applied to its dot (Y kept)
move:   sta b
        cmp #$FF                        ; ABSENT: not playing, or gone
        bne :+
        lda mask
        and bits,x
        beq @r
        jsr erase
        lda mask
        eor bits,x
        sta mask
@r:     rts
:       lda mask
        and bits,x
        beq @r
        jsr erase
        lsr b                           ; up
        bcc :+
        dec dy,x
        bpl :+
        lda #ROWS - 1
        sta dy,x
:       lsr b                           ; down
        bcc :+
        inc dy,x
        lda dy,x
        cmp #ROWS
        bcc :+
        lda #0
        sta dy,x
:       lsr b                           ; left
        bcc :+
        dec dx,x
        bpl :+
        lda #39
        sta dx,x
:       lsr b                           ; right
        bcc :+
        inc dx,x
        lda dx,x
        cmp #40
        bcc :+
        lda #0
        sta dx,x
:       jmp draw

; after: a step done: next + 1; a checksum after every 25th; the result
after:  ldx #3                          ; (the dots drawn again: one may have
:       jsr draw                        ; erased another)
        dex
        bpl :-
        lda c25
        bne @nosum
        lda relay::next                 ; this step's checksum: the places
        sta relay::sumstep
        lda relay::next + 1
        sta relay::sumstep + 1
        lda #0
        sta relay::sum
        sta relay::sum + 1
        ldx #3
@s:     lda mask
        and bits,x
        beq @ns
        lda dy,x                        ; sum += y * 40 + x (as 16 bits)
        sta t
        lda #0
        sta t + 1
        jsr times40
        lda t
        clc
        adc dx,x
        bcc :+
        inc t + 1
:       clc
        adc relay::sum
        sta relay::sum
        lda t + 1
        adc relay::sum + 1
        sta relay::sum + 1
@ns:    dex
        bpl @s
@nosum: inc c25
        lda c25
        cmp #25
        bcc :+
        lda #0
        sta c25
:       lda relay::next + 1             ; the last step: the result
        cmp #>(DEMO_STEPS - 1)
        bne @inc
        lda relay::next
        cmp #<(DEMO_STEPS - 1)
        bne @inc
        jsr result
@inc:   inc relay::next
        bne :+
        inc relay::next + 1
:       rts

; result: the dot furthest right wins (the lowest slot of a tie); the counts
; are each dot's column and row. Every machine computes the same.
result: lda relay::next
        sta relay::rstep
        lda relay::next + 1
        sta relay::rstep + 1
        lda #$FF
        sta relay::winner
        sta best
        ldx #0
@w:     lda dx,x
        sta relay::score,x
        lda dy,x
        sta relay::other,x
        lda mask
        and bits,x
        beq @nx
        lda best
        cmp #$FF
        beq @take
        lda dx,x
        cmp best
        bcc @nx
        beq @nx
@take:  lda dx,x
        sta best
        stx relay::winner
@nx:    inx
        cpx #4
        bne @w
        lda #1
        sta resulting
        ldy #<s_result
        lda #>s_result
        jmp status

; times40: t (16 bits) * 40
times40:
        asl t                           ; *8
        rol t + 1
        asl t
        rol t + 1
        asl t
        rol t + 1
        lda t
        sta u
        lda t + 1
        sta u + 1
        asl t                           ; *32
        rol t + 1
        asl t
        rol t + 1
        lda t                           ; + *8
        clc
        adc u
        sta t
        lda t + 1
        adc u + 1
        sta t + 1
        rts

; draw / erase: slot X's dot (X, Y kept)
draw:   lda mask
        and bits,x
        beq @r
        jsr place
        txa
        clc
        adc #$31                        ; "1"-"4"
        sta (q),y
        lda colours,x
        sta (r),y
        ldy ysv
@r:     rts
erase:  jsr place
        lda #' '
        sta (q),y
        ldy ysv
        rts

; place: q / r the screen / colour row of slot X's dot, Y its column (the
; caller's Y in ysv)
place:  sty ysv
        lda dy,x
        clc
        adc #TOP
        tay
        lda rowl,y
        sta q
        sta r
        lda rowh,y
        sta q + 1
        clc
        adc #>(COLOUR - SCREEN)
        sta r + 1
        ldy dx,x
        rts

; --- text ------------------------------------------------------------------------
show_lobby:
        ldy #<s_lobby
        lda #>s_lobby
        jsr status
        ldx #3                          ; the players' names on rows 6-9
@p:     txa
        pha
        clc
        adc #6
        tax
        jsr clrrow
        pla
        tax
        lda relay::rx + 7               ; present?
        and bits,x
        beq @n
        txa
        pha
        clc
        adc #6
        sta row
        txa                             ; NAMES: rx + 8 + 8 * slot
        asl
        asl
        asl
        clc
        adc #8
        tay
        ldx #0
:       lda relay::rx,y
        beq :+
        jsr ascsc
        sta name,x
        iny
        inx
        cpx #8
        bne :-
:       lda #0
        sta name,x
        ldx row
        ldy #<name
        lda #>name
        jsr print
        pla
        tax
@n:     dex
        bpl @p
        rts

; status: the text A:Y on row 2
status: pha
        tya
        pha
        ldx #2
        jsr clrrow
        pla
        tay
        pla
        ldx #2
        ; falls into print

; print: the screen codes at A:Y (ended by 0) at row X, column 0
print:  sty p
        sta p + 1
        lda rowl,x
        sta q
        lda rowh,x
        sta q + 1
        ldy #0
:       lda (p),y
        beq :+
        sta (q),y
        iny
        bne :-
:       rts

clrrow: lda rowl,x
        sta q
        lda rowh,x
        sta q + 1
        lda #' '
        ldy #39
:       sta (q),y
        dey
        bpl :-
        rts

cls:    ldx #0
:       lda #' '
        sta SCREEN,x
        sta SCREEN + $100,x
        sta SCREEN + $200,x
        sta SCREEN + $2E8,x
        lda #1
        sta COLOUR,x
        sta COLOUR + $100,x
        sta COLOUR + $200,x
        sta COLOUR + $2E8,x
        inx
        bne :-
        rts

; ascsc: ASCII A (A-Z 0-9 -) as a screen code
ascsc:  cmp #'A'
        bcc :+
        sbc #$40
:       rts

; fail / fail_n: the text A:Y as the status (fail_n with the number in
; reason after it), then back to BASIC
fail_n: jsr status
        lda reason
        clc
        adc #$30
        ldy #39
        sta (q),y
        rts
fail:   jmp status

; --- data -------------------------------------------------------------------------
.macro sc text                          ; screen codes, ended by 0
        .repeat .strlen(text), i
        .if .strat(text, i) >= 'A' && .strat(text, i) <= 'Z'
        .byte .strat(text, i) - 'A' + 1
        .else
        .byte .strat(text, i)
        .endif
        .endrepeat
        .byte 0
.endmacro
s_title:   sc "DOTS: A C64 RELAY EXAMPLE"
s_nouci:   sc "TURN THE COMMAND INTERFACE ON"
s_nonet:   sc "NO NETWORK"
s_joining: sc "JOINING THE RELAY"
s_lobby:   sc "IN THE LOBBY, WAITING FOR PLAYERS"
s_refused: sc "REFUSED BY THE RELAY, REASON"
s_playing: sc "PLAYING: MOVE WITH A JOYSTICK"
s_desync:  sc "DESYNC: THE MACHINES DIFFER"
s_result:  sc "THE ROUND IS OVER: SENDING THE RESULT"
s_end:     sc "GAME OVER, END REASON"
gamecode:  .byte DEMO_GAME
groupcode: .byte DEMO_GROUP
           .res 4 - .strlen(DEMO_GROUP), 0
guest:     .byte "GUEST", 0, 0, 0
bits:      .byte 1, 2, 4, 8
colours:   .byte 7, 3, 5, 10            ; yellow, cyan, green, light red
rowl:   .repeat 25, i
        .byte <(SCREEN + 40 * i)
        .endrepeat
rowh:   .repeat 25, i
        .byte >(SCREEN + 40 * i)
        .endrepeat

slot:   .res 1
mask:   .res 1
timer:  .res 1
jlast:  .res 1                          ; $A2 at the last look
jgone:  .res 1
reason: .res 1
k:      .res 1
b:      .res 1
c25:    .res 1
best:   .res 1
resulting: .res 1
row:    .res 1
ysv:    .res 1
ysteps: .res 1
t:      .res 2
u:      .res 2
dx:     .res 4
dy:     .res 4
name:   .res 9

RELAY_ZP = $FB
        .include "relay.inc"
