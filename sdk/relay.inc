; SPDX-License-Identifier: GPL-3.0-or-later
; Copyright (C) 2026 Michael Hartman
;
; relay.inc - talk to the C64 relay (docs/guide.md) from assembly: the
; Ultimate's command interface, a UDP socket to the relay, the messages of
; protocol version 5, and VICX.ID / VICX.RLY. For ca65, ASCII strings (the
; default target, -t none). No KERNAL, no interrupts of its own.
;
;       RELAY_ZP   = $FB                ; (optional) 2 zero-page bytes it uses (not put back)
;       RELAY_PORT = 6465               ; (optional) the built-in relay's port
;       RELAY_INPUT = 1                 ; (optional) the game's input size: 1, 2
;                                       ; or 4 bytes a player a step, as it is
;                                       ; registered (the relay refuses another)
;       RELAY_CUSTOM_HOST = 1           ; (optional) with:
;       .define RELAY_HOST "relay.example.com"
;       .include "relay.inc"
;
;       jsr relay::init                 ; carry set: no command interface
;       ...set relay::game (4 bytes), relay::group (4, $00s: quick match)
;       jsr relay::open                 ; carry set: no network
;       jsr relay::hello                ; HELLO in relay::tx, A = its length
;       jsr relay::send
;       jsr relay::recv                 ; A = the datagram's length (0: none),
;                                       ; the message in relay::rx (type first)
;
; relay::init reads VICX.RLY (host[:port], beside VICX.ID; it replaces the
; built-in relay) and VICX.ID (the name and token the player registered,
; into relay::name and relay::token; relay::idok = 1 when there was one).
;
; Requests that are answered once (REGISTER, QUERY, GAMES) go through
; relay::ask, which resends them and handles the address check: a CHALLENGE's
; cookie is kept in relay::cookie and the request sent again with it. In a
; lobby and a match a game sends and reads itself (relay::send, relay::recv);
; when a CHALLENGE comes to a HELLO, relay::recv keeps its cookie too, and the
; next relay::hello carries it.
;
; Run it at 1 MHz with I/O visible. A call takes a few milliseconds, but a
; READ with nothing waiting (relay::recv) waits 40 ms on an Ultimate before
; it answers: time a game by a clock (its own raster interrupt, the KERNAL's
; jiffies), not by how often it reads.
;
; A match's input is relay::INSIZE bytes (RELAY_INPUT): relay::inp, the
; first byte's top bit cleared by the relay ($FF is ABSENT). A STEPS row is
; relay::ROWLEN bytes: each slot's input in turn.

.assert 'a' = $61, error, "relay.inc needs ASCII strings: assemble with ca65's default target (-t none)"

.ifndef RELAY_ZP
RELAY_ZP = $FB
.endif
.ifndef RELAY_PORT
RELAY_PORT = 6465
.endif
.ifndef RELAY_INPUT
RELAY_INPUT = 1
.endif
.assert RELAY_INPUT = 1 .or RELAY_INPUT = 2 .or RELAY_INPUT = 4, error, "RELAY_INPUT: 1, 2 or 4"
.ifndef RELAY_CUSTOM_HOST
.define RELAY_HOST "arena.nebulasleuth.com"
.endif

.scope relay

; --- the command interface -----------------------------------------------------
UCTRL   = $DF1C                         ; control / status
UCMD    = $DF1D                         ; command data; reads its ID ($C9)
URESP   = $DF1E                         ; reply data
USTAT   = $DF1F                         ; status data
U_DACC  = $02
U_ERR   = $08
U_STATE = $30
U_STATAV = $40
U_DATAAV = $80
C_PUSH  = $01
C_DACC  = $02
C_ABORT = $04
C_CLRERR = $08
T_DOS   = $01
T_NET   = $03

; --- the protocol ----------------------------------------------------------------
VERSION = 5
INSIZE  = ::RELAY_INPUT                 ; input bytes a player a step
ROWLEN  = 4 * INSIZE                    ; a STEPS row
.if INSIZE = 1
ROWSHIFT = 2                            ; ROWLEN = 1 << ROWSHIFT
.elseif INSIZE = 2
ROWSHIFT = 3
.else
ROWSHIFT = 4
.endif
HOSTMAX = 63
TRIES   = 8                             ; relay::ask: sends
POLLS   = 40                            ; ... and reads after each (about 10 ms apart)

p       = ::RELAY_ZP                    ; 2: a pointer

; =============================================================================
; init: the command interface ready, VICX.RLY and VICX.ID read. Carry set:
; no command interface (turn it on in the Ultimate's menu).
init:   lda UCMD
        cmp #$C9
        beq :+
        sec
        rts
:       jsr reset
        lda #<c_ident                   ; (the first command after the interface
        ldx #>c_ident                   ; is switched on can fail)
        jsr cmd
        jsr load_rly
        jsr load_id
        clc
        rts

; open: the socket to the relay (three tries). Carry set: no network.
open:   lda isopen
        beq :+
        clc
        rts
:       lda #3
        sta tries
@try:   lda #<c_open
        ldx #>c_open
        jsr dos
        bcc @ok
        jsr reset
        dec tries
        bne @try
        sec
        rts
@ok:    lda rbuf
        sta sock
        lda #1
        sta isopen
        clc
        rts

close:  lda isopen
        beq :+
        lda #3
        sta cbuf
        lda #T_NET
        sta cbuf + 1
        lda #$09                        ; CLOSE
        sta cbuf + 2
        lda sock
        sta cbuf + 3
        lda #<cbuf
        ldx #>cbuf
        jsr cmd
        lda #0
        sta isopen
:       rts

; send: tx (A bytes, 1-120) as one datagram. Carry set: it failed.
send:   sta txlen
        tax
        dex
:       lda tx,x
        sta cbuf + 4,x
        dex
        bpl :-
        lda txlen
        clc
        adc #3
        sta cbuf
        lda #T_NET
        sta cbuf + 1
        lda #$11                        ; WRITE: the socket, then the data
        sta cbuf + 2
        lda sock
        sta cbuf + 3
        lda #<cbuf
        ldx #>cbuf
        jmp cmd

; recv: one datagram, if one waits: A = its length (0: none; at most 250),
; the message in rx. A CHALLENGE's cookie is kept in cookie (and A returned
; as for any message). Carry set: the command interface failed.
recv:   lda #5
        sta cbuf
        lda #T_NET
        sta cbuf + 1
        lda #$10                        ; READ: the socket, the most (2)
        sta cbuf + 2
        lda sock
        sta cbuf + 3
        lda #250
        sta cbuf + 4
        lda #0
        sta cbuf + 5
        lda #<cbuf
        ldx #>cbuf
        jsr cmd
        bcs @r
        lda rlen                        ; the reply: length (2), the datagram
        cmp #3
        bcc @none
        lda rbuf + 1
        bne @none
        lda rbuf
        beq @none
        cmp #251                        ; (250 at most, and all of it in the reply)
        bcs @none
        clc
        adc #2
        cmp rlen
        beq :+
        bcs @none
:       lda rbuf
        sta rxlen
        ldx #0                          ; (upwards: a count from 129 on is negative)
:       lda rbuf + 2,x
        sta rx,x
        inx
        cpx rxlen
        bne :-
        lda rx
        cmp #'C'
        bne @got
        lda rxlen
        cmp #9
        bne @got
        ldx #7
:       lda rx + 1,x
        sta cookie,x
        dex
        bpl :-
@got:   lda rxlen
        clc
@r:     rts
@none:  lda #0
        sta rxlen
        clc
        rts

; ask: tx (A bytes, the COOKIE its last 8) to the relay until an answer of
; type X comes: carry clear, it in rx (rxlen bytes). On a CHALLENGE the cookie
; goes into tx and it is sent again. Carry set: no answer.
ask:    sta asklen
        stx want
        jsr open
        bcs @none
        lda #TRIES
        sta tries
@send:  jsr put_cookie
        lda asklen
        jsr send
        bcs @none
        lda #POLLS
        sta polls
@poll:  jsr recv
        bcs @none
        beq @wait
        lda rx
        cmp #'C'
        bne @ans
        lda rxlen
        cmp #9
        beq @again                      ; (recv kept the cookie)
        bne @wait                       ; (a damaged CHALLENGE: not an answer)
@ans:   cmp want
        bne @wait
        clc
        rts
@wait:  jsr tick
        dec polls
        bne @poll
@again: dec tries
        bne @send
@none:  sec
        rts

; put_cookie: cookie into tx's last 8 bytes (of asklen)
put_cookie:
        lda asklen
        sec
        sbc #8
        tax
        ldy #0
:       lda cookie,y
        sta tx,x
        inx
        iny
        cpy #8
        bne :-
        rts

; =============================================================================
; The messages, built in tx: A = the length. The fields come from the
; variables below; the cookie from cookie.

; hello: HELLO (35): version, game, name, group, token, input size, cookie
hello:  lda #'H'
        sta tx
        lda #VERSION
        sta tx + 1
        lda #INSIZE
        sta tx + 26
        ldx #3
:       lda game,x
        sta tx + 2,x
        lda group,x
        sta tx + 14,x
        dex
        bpl :-
        ldx #7
:       lda name,x
        sta tx + 6,x
        lda token,x
        sta tx + 18,x
        lda cookie,x
        sta tx + 27,x
        dex
        bpl :-
        lda #35
        rts

; input: INPUT (7 + INSIZE): next (2), inp (INSIZE), sumstep (2, $FFFF
; none), sum (2)
input:  lda #'I'
        sta tx
        ldx #5 + INSIZE
:       lda next,x                      ; (next, inp, sumstep, sum: in a row)
        sta tx + 1,x
        dex
        bpl :-
        lda #7 + INSIZE
        rts

; size_ok: carry clear when START (in rx) is for this input size: version
; 5's START ends with it (offset 41)
size_ok:
        lda rxlen
        cmp #42
        bne @no
        lda rx + 41
        cmp #INSIZE
        bne @no
        clc
        rts
@no:    sec
        rts

; result: RESULT (12): step (2), winner ($FF none), score (4), other (4)
result: lda #'F'
        sta tx
        ldx #10
:       lda rstep,x                     ; (rstep, winner, score, other: in a row)
        sta tx + 1,x
        dex
        bpl :-
        lda #12
        rts

; bye: BYE (1)
bye:    lda #'B'
        sta tx
        lda #1
        rts

; register: REGISTER (17): name, cookie. The answer is KEY: status, token.
register:
        lda #'N'
        sta tx
        ldx #7
:       lda name,x
        sta tx + 1,x
        lda cookie,x
        sta tx + 9,x
        dex
        bpl :-
        lda #17
        rts

; query: QUERY (22) for page A of game's leaderboard, name's own row too
query:  sta tx + 5
        lda #'Q'
        sta tx
        ldx #3
:       lda game,x
        sta tx + 1,x
        dex
        bpl :-
        ldx #7
:       lda name,x
        sta tx + 6,x
        lda cookie,x
        sta tx + 14,x
        dex
        bpl :-
        lda #22
        rts

; =============================================================================
; VICX.ID and VICX.RLY: at the root of /SD, else /Usb0, else /Usb1, else in
; the Ultimate's home folder (where every VIC-X game looks).

; load_id: VICX.ID (the name, 8, then the token, 8) into name and token,
; idok = 1, when it holds a name of A-Z 0-9 -
load_id:
        lda #0
        sta idok
        lda #<c_ido
        ldx #>c_ido
        jsr fopen
        bcs @r
        lda #0
        sta rlen
        lda #<c_idr
        ldx #>c_idr
        jsr cmd
        lda rlen
        cmp #16
        bcc @cl
        ldx #0
@c:     lda rbuf,x
        beq @pad
        cmp #'-'
        beq @ok
        cmp #'0'
        bcc @cl
        cmp #'9' + 1
        bcc @ok
        cmp #'A'
        bcc @cl
        cmp #'Z' + 1
        bcs @cl
@ok:    inx
        cpx #8
        bne @c
        beq @take
@pad:   cpx #0
        beq @cl
:       lda rbuf,x
        bne @cl
        inx
        cpx #8
        bne :-
@take:  ldx #7
:       lda rbuf,x
        sta name,x
        lda rbuf + 8,x
        sta token,x
        dex
        bpl :-
        lda #1
        sta idok
@cl:    jsr fclose
@r:     rts

; load_rly: VICX.RLY (host[:port]) into c_open, or the built-in relay
load_rly:
        lda #<c_rlo
        ldx #>c_rlo
        jsr fopen
        bcs @r
        lda #0
        sta rlen
        lda #<c_rlr
        ldx #>c_rlr
        jsr cmd
        jsr rly_parse
        jmp fclose
@r:     rts

rly_parse:
        ldx #0
        lda rlen                        ; (a UTF-8 mark at the start: passed)
        cmp #3
        bcc @sp
        lda rbuf
        cmp #$EF
        bne @sp
        lda rbuf + 1
        cmp #$BB
        bne @sp
        lda rbuf + 2
        cmp #$BF
        bne @sp
        ldx #3
@sp:    cpx rlen                        ; spaces and tabs before it: passed
        bcs @b1
        lda rbuf,x
        cmp #' '
        beq :+
        cmp #9
        bne @host
:       inx
        bne @sp
@host:  stx rl_s
@hc:    cpx rlen                        ; the host: to ":", a space or a
        bcs @hend                       ; control character, or the end
        lda rbuf,x
        cmp #':'
        beq @hend
        cmp #'!'
        bcc @hend
        cmp #$7F
        bcs @b1
        inx
        bne @hc
@b1:    rts
@hend:  txa
        sec
        sbc rl_s
        beq @b1
        cmp #HOSTMAX + 1
        bcs @b1
        sta rl_n
        lda #<::RELAY_PORT              ; no port: the built-in one
        sta rl_p
        lda #>::RELAY_PORT
        sta rl_p + 1
        cpx rlen
        bcs @nop
        lda rbuf,x
        cmp #':'
        beq @port
@nop:   jmp @ok
@port:  lda #0                          ; the port: digits, to a space or a
        sta rl_p                        ; control character, or the end
        sta rl_p + 1
        inx
        cpx rlen
        bcs @bad
        lda rbuf,x
        cmp #'!'
        bcc @bad
@pd:    cpx rlen
        bcs @pend
        lda rbuf,x
        cmp #'!'
        bcc @pend
        sec
        sbc #'0'
        cmp #10
        bcs @bad
        pha
        asl rl_p                        ; rl_p * 10 + the digit, to 65535
        rol rl_p + 1
        bcs @badp
        lda rl_p
        sta rl_q
        lda rl_p + 1
        sta rl_q + 1
        asl rl_p
        rol rl_p + 1
        bcs @badp
        asl rl_p
        rol rl_p + 1
        bcs @badp
        lda rl_p
        clc
        adc rl_q
        sta rl_p
        lda rl_p + 1
        adc rl_q + 1
        sta rl_p + 1
        bcs @badp
        pla
        clc
        adc rl_p
        sta rl_p
        bcc :+
        inc rl_p + 1
        beq @bad
:       inx
        bne @pd
@badp:  pla
@bad:   rts
@pend:  lda rl_p
        ora rl_p + 1
        beq @bad
@ok:    ldy #0                          ; into c_open
        ldx rl_s
:       lda rbuf,x
        sta c_host,y
        inx
        iny
        cpy rl_n
        bne :-
        lda #0
        sta c_host,y
        tya
        clc
        adc #5                          ; the target, UDP, the port, the 0
        sta c_open
        lda rl_p
        sta c_open + 3
        lda rl_p + 1
        sta c_open + 4
        rts

; fopen: the file of the open command A/X opened in the first folder that
; has it. Carry set: none.
fopen:  sta fo
        stx fo + 1
        lda #0
        sta di
@dir:   ldx di
        lda dirl,x
        pha
        lda dirh,x
        tax
        pla
        jsr dos
        bcs @next
        lda fo
        ldx fo + 1
        jsr dos
        bcc @r
@next:  inc di
        lda di
        cmp #4
        bcc @dir
@r:     rts

fclose: lda #<c_fclose
        ldx #>c_fclose
        ; falls into dos

; dos: the command A/X; carry set unless its status is 00
dos:    jsr cmd
        bcs @r
        lda sbuf
        cmp #'0'
        bne @no
        lda sbuf + 1
        cmp #'0'
        bne @no
        clc
        rts
@no:    sec
@r:     rts

; =============================================================================
; cmd: the command at A/X (its length, then its bytes) to its end: the reply
; in rbuf (rlen bytes, at most 255), the status in sbuf (ASCII, ended by 0).
; Carry set: no end in about 20 s (aborted).
cmd:    sta p
        stx p + 1
        ldy #0
        lda (p),y
        sta clen
:       iny
        lda (p),y
        sta UCMD
        cpy clen
        bne :-
        lda #C_PUSH
        sta UCTRL
        lda #16
        sta wt
        ldx #0
        ldy #0
@wait:  lda UCTRL                       ; finished: not busy, not state $10
        lsr
        bcs @busy
        and #U_STATE >> 1
        cmp #$10 >> 1
        bne @done
@busy:  dex
        bne @wait
        dey
        bne @wait
        dec wt
        bne @wait
        jsr reset
        lda #0
        sta rlen
        sta sbuf
        sec
        rts
@done:  lda UCTRL
        and #U_ERR
        beq :+
        lda #C_CLRERR
        sta UCTRL
:       ldx #0
@data:  lda UCTRL
        and #U_DATAAV
        beq @stat
        lda URESP
        cpx #255
        beq @data
        sta rbuf,x
        inx
        bne @data
@stat:  stx rlen
        ldx #0
@st:    lda UCTRL
        and #U_STATAV
        beq @end
        lda USTAT
        cpx #15
        bcs @st
        sta sbuf,x
        inx
        bne @st
@end:   lda #0
        sta sbuf,x
        lda UCTRL                       ; acknowledge
        and #U_STATE
        beq @idle
        lda #C_DACC
        sta UCTRL
        ldx #0
:       lda UCTRL
        and #U_DACC
        beq @idle
        dex
        bne :-
@idle:  clc
        rts

; reset: anything pending aborted, the error cleared, idle (a while at most)
reset:  lda #C_ABORT | C_CLRERR
        sta UCTRL
        ldx #0
        ldy #0
:       lda UCTRL
        and #U_STATE
        beq :+
        dex
        bne :-
        dey
        bne :-
:       rts

; tick: until the raster line's low byte is next 0 (twice a frame: about
; 10 ms on PAL, 8 ms on NTSC)
tick:   lda $D012
        beq tick
:       lda $D012
        bne :-
        rts

; =============================================================================
dirl:   .byte <c_sd, <c_usb0, <c_usb1, <c_home
dirh:   .byte >c_sd, >c_usb0, >c_usb1, >c_home
c_sd:   .byte 5, T_DOS, $11, "/SD"      ; DOS: change folder
c_usb0: .byte 7, T_DOS, $11, "/Usb0"
c_usb1: .byte 7, T_DOS, $11, "/Usb1"
c_home: .byte 2, T_DOS, $17             ; DOS: the home folder
c_ido:  .byte 10, T_DOS, $02, $01, "VICX.ID"
c_idr:  .byte 4, T_DOS, $04, 16, 0
c_rlo:  .byte 11, T_DOS, $02, $01, "VICX.RLY"
c_rlr:  .byte 4, T_DOS, $04, 80, 0
c_fclose: .byte 2, T_DOS, $03
c_ident: .byte 2, T_NET, $01
.assert .strlen(RELAY_HOST) >= 1 .and .strlen(RELAY_HOST) <= HOSTMAX, error, "RELAY_HOST: 1-63 characters"
c_open: .byte .strlen(RELAY_HOST) + 5, T_NET, $08, <::RELAY_PORT, >::RELAY_PORT
c_host: .byte RELAY_HOST, 0             ; (VICX.RLY's, if there is one)
        .res HOSTMAX - .strlen(RELAY_HOST), 0

; --- the fields of the messages (set these) ------------------------------------
game:   .res 4                          ; the game's code, e.g. "ARNA"
name:   .res 8                          ; the player's name ($00-padded)
group:  .res 4                          ; a group code, $00s for quick match
token:  .res 8                          ; the name's token, $00s for a guest
cookie: .res 8                          ; the address check's (kept by recv)
next:   .res 2                          ; INPUT: the first step not held yet
inp:                                    ; INPUT: this step's input (INSIZE bytes)
stick:  .res INSIZE                     ; (stick: its first byte)
sumstep: .res 2                         ; INPUT: the checksum's step ($FFFF none)
sum:    .res 2                          ; INPUT: the checksum
rstep:  .res 2                          ; RESULT: the step the round ended at
winner: .res 1                          ; RESULT: the winner's slot, $FF none
score:  .res 4                          ; RESULT: a count per slot
other:  .res 4                          ; RESULT: another count per slot
idok:   .res 1                          ; 1: VICX.ID gave name and token

; --- the datagrams ----------------------------------------------------------------
tx:     .res 128                        ; what send / ask send
rx:     .res 256                        ; what recv got (rxlen bytes)
rxlen:  .res 1

; --- its own ----------------------------------------------------------------------
sock:   .res 1
isopen: .res 1
txlen:  .res 1
asklen: .res 1
want:   .res 1
tries:  .res 1
polls:  .res 1
clen:   .res 1
wt:     .res 1
rlen:   .res 1
sbuf:   .res 16
cbuf:   .res 136
rbuf:   .res 256
fo:     .res 2
di:     .res 1
rl_s:   .res 1
rl_n:   .res 1
rl_p:   .res 2
rl_q:   .res 2

.endscope
