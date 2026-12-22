; SPDX-License-Identifier: GPL-3.0-or-later
; Copyright (C) 2026 Michael Hartman
;
; relaymgr.inc - the relay manager: a full screen a game can include, where
; the player manages its name on the relay (github.com/NebulaSleuth/Relay):
;
;   - its name, registered or not, and its token (16 hex digits, the login
;     for the relay's web pages);
;   - CHANGE NAME: a new name is registered (REGISTER), a registered one is
;     renamed (RENAME, its results go with it); VICX.ID is written;
;   - GAMES AND HIGH SCORES: the games on the relay (GAMES), and each one's
;     leaderboard (QUERY), page by page, the player's own row marked;
;   - RESET MY HISTORY: the player's recorded results removed (RESET), in
;     one game (from its leaderboard) or in every game.
;
; Usage (ca65, ASCII strings: the default target, -t none):
;
;       RM_PORT   = 6465                ; (optional) the built-in relay's port
;       RM_ZP     = $FB                 ; (optional) 4 zero-page bytes, put back on return
;       RM_SCREEN = $0400               ; (optional) the text screen it draws on
;       RM_CUSTOM_HOST = 1              ; (optional) with:
;       .define RM_HOST "relay.example.com"
;       .include "relaymgr.inc"
;       ...
;       jsr rm::run                     ; returns when the player presses RUN/STOP
;
; After rm::run, rm::id holds VICX.ID as it is now (the name, 8 bytes ASCII
; padded with $00, then the token, 8 bytes; $00s for a guest) and rm::idok
; is 1 when it was read or written. A game that keeps the name and token in
; its own HELLO copies them from there.
;
; What it needs and what it changes:
;
;   - An Ultimate (C64 Ultimate, Ultimate 64, Ultimate-II+) with the command
;     interface on. Without it the screen says so and RUN/STOP returns.
;   - I/O at $D000-$DFFF. It runs with interrupts off (php/sei, plp on
;     return) and without the KERNAL: its own keyboard scan, its own timing
;     from the raster line, its own text on RM_SCREEN with the character
;     ROM (RM_SCREEN must be in VIC bank 0 or 2, outside $1000-$1FFF).
;   - It saves and puts back the VIC-II, CIA and zero-page bytes it uses.
;     RM_SCREEN's 1000 bytes and the colour RAM are its own while it runs:
;     the game redraws its screen afterwards. $D011's bit 7 cannot be read
;     back (a read gives the raster line's), so it is put back as 0: a game
;     with a raster interrupt sets $D011 bit 7 and $D012 again.
;   - Run it at 1 MHz (turbo off): the command interface wants it.
;   - The command interface's DOS target is left in the folder where
;     VICX.ID was looked for, as every VIC-X game's start does. A socket of
;     the game's own stays open; the manager opens and closes its own.
;   - VICX.RLY (host[:port], made on a PC, beside VICX.ID) replaces the
;     built-in relay, as in every VIC-X game. VICX.ID is looked for, and
;     written, at the root of /SD, else /Usb0, else /Usb1, else in the
;     Ultimate's home folder.
;
; The messages are the relay's protocol version 4 (docs/guide.md), with the
; address check: a CHALLENGE's cookie goes into the request, sent again.

.assert 'a' = $61, error, "relaymgr.inc needs ASCII strings: assemble with ca65's default target (-t none)"

.ifndef RM_PORT
RM_PORT = 6465
.endif
.ifndef RM_ZP
RM_ZP = $FB
.endif
.ifndef RM_SCREEN
RM_SCREEN = $0400
.endif
.ifndef RM_CUSTOM_HOST
.define RM_HOST "arena.nebulasleuth.com"
.endif

.macro rm_sc text                       ; screen codes (upper case), ended by 0
        .repeat .strlen(text), i
        .if .strat(text, i) >= 'A' && .strat(text, i) <= 'Z'
        .byte .strat(text, i) - 'A' + 1
        .elseif .strat(text, i) >= 'a' && .strat(text, i) <= 'z'
        .byte .strat(text, i) - 'a' + 1
        .else
        .byte .strat(text, i)
        .endif
        .endrepeat
        .byte 0
.endmacro

.scope rm

; --- hardware -----------------------------------------------------------------
UCTRL   = $DF1C                         ; the command interface: control / status
UCMD    = $DF1D                         ; command data / its ID ($C9)
URESP   = $DF1E                         ; reply data
USTAT   = $DF1F                         ; status data
U_BUSY  = $01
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
N_IDENT = $01
N_UDP   = $08
N_CLOSE = $09
N_READ  = $10
N_WRITE = $11

SCR     = ::RM_SCREEN
COLR    = $D800
p       = ::RM_ZP                         ; 2: a pointer
q       = ::RM_ZP + 2                     ; 2: the screen row
.assert (SCR & $03FF) = 0, error, "RM_SCREEN: a multiple of $400"
.if (SCR & $C000) = $0000
BANKBITS = 3
.elseif (SCR & $C000) = $8000
BANKBITS = 1
.else
.error "RM_SCREEN: in VIC bank 0 or 2, where the character ROM is"
.endif
.assert (SCR & $3000) <> $1000, error, "RM_SCREEN: not at $1000-$1FFF (the character ROM)"
D018V   = ((SCR & $3C00) >> 6) | $04    ; the screen, the character ROM at $1000

MSGROW  = 22                            ; the message line
COL_BG  = 0                             ; black
COL_BD  = 11                            ; dark grey
COL_TXT = 15                            ; light grey
COL_TTL = 1                             ; white
COL_MSG = 7                             ; yellow
COL_ME  = 13                            ; light green
COL_KEY = 3                             ; cyan

K_STOP  = $03
K_RET   = $0D
K_DEL   = $14

TRIES   = 8                             ; a request sent up to 8 times,
POLLS   = 10                            ; read up to 10 times after each: an empty
                                        ; READ waits 40 ms on an Ultimate, then a
                                        ; tick, so some 0.5 s a try and 4 s in all,
                                        ; past the relay's one REGISTER/RENAME/RESET
                                        ; a second (a repeat inside it is dropped)
GROWS   = 6                             ; games on a LIST page
GROW    = 38                            ; a LIST row: GAME, title, score, other, ranked
BROWS   = 10                            ; rows on a PAGE
R_D011  = 5                             ; $D011's place in regl/regh (Data)
HOSTMAX = 63
RLY_MAX = 80

; =============================================================================
; rm::run: the manager, until RUN/STOP
; =============================================================================
run:    php
        sei
        cld
        ldx #3                          ; the zero page it borrows
:       lda ::RM_ZP,x
        sta zsave,x
        dex
        bpl :-
        ldx #NREGS - 1                  ; the registers it changes
:       lda regl,x
        sta p
        lda regh,x
        sta p + 1
        ldy #0
        lda (p),y
        sta rsave,x
        dex
        bpl :-
        lda rsave + R_D011              ; (bit 7 read is the raster line's, not ours)
        and #$7F
        sta rsave + R_D011
        lda #0                          ; the screen: text, the character ROM
        sta $D015
        sta $D01A
        lda $DD02
        ora #3
        sta $DD02
        lda $DD00
        and #$FC
        ora #BANKBITS
        sta $DD00
        lda #D018V
        sta $D018
        lda #$1B
        sta $D011
        lda #$C8
        sta $D016
        lda #COL_BD
        sta $D020
        lda #COL_BG
        sta $D021
        lda #$FF                        ; the keyboard
        sta $DC02
        lda #0
        sta $DC03
        sta handle_ok
        sta idok
        sta msg + 1
        sta msgn
        jsr scan                        ; (a key still down from the game: not a press)
        sta lastk
        jsr cls
        ldx #0
        lda UCMD
        cmp #$C9
        bne :+
        inx
:       stx uci
        txa
        beq @menu
        jsr say_reading
        jsr uci_reset
        jsr load_rly
        jsr load_id
@menu:  jsr main
        jsr net_close
        ldx #NREGS - 1
:       lda regl,x
        sta p
        lda regh,x
        sta p + 1
        ldy #0
        lda rsave,x
        sta (p),y
        dex
        bpl :-
        ldx #3
:       lda zsave,x
        sta ::RM_ZP,x
        dex
        bpl :-
        plp
        rts

say_reading:
        lda #<s_reading
        ldx #>s_reading
        jmp say

; =============================================================================
; The screens
; =============================================================================
main:   jsr cls
        ldx #0
        jsr at
        lda #<s_title
        ldx #>s_title
        jsr puts
        ldx #0
        lda #COL_TTL
        jsr rowcol
        ldx #2
        jsr at
        lda #<s_relay
        ldx #>s_relay
        jsr puts
        jsr put_host
        ldx #4
        jsr at
        lda #<s_name
        ldx #>s_name
        jsr puts
        lda id
        bne :+
        lda #<s_noname
        ldx #>s_noname
        jsr puts
        jmp @kind
:       jsr put_idname
@kind:  ldx #5
        jsr at
        ldy #7
        sty cx
        jsr kind
        tax
        lda kindl,x
        pha
        lda kindh,x
        tax
        pla
        jsr puts
        jsr kind
        cmp #2
        bne @menu
        ldx #6
        jsr at
        lda #<s_token
        ldx #>s_token
        jsr puts
        jsr put_token
@menu:  ldx #9
        jsr at
        lda #<s_m1
        ldx #>s_m1
        jsr puts
        ldx #11
        jsr at
        lda #<s_m2
        ldx #>s_m2
        jsr puts
        ldx #13
        jsr at
        lda #<s_m3
        ldx #>s_m3
        jsr puts
        ldx #9
        lda #COL_KEY
        jsr rowcol
        ldx #11
        lda #COL_KEY
        jsr rowcol
        ldx #13
        lda #COL_KEY
        jsr rowcol
        lda #<s_mfoot
        ldx #>s_mfoot
        jsr foot
        lda uci
        bne :+
        lda #<s_nouci
        ldx #>s_nouci
        jsr post
:       jsr showmsg
@key:   jsr getkey
        cmp #K_STOP
        bne :+
        rts
:       ldx uci
        beq @key
        cmp #'1'
        bne :+
        jsr games
        jmp main
:       cmp #'2'
        bne :+
        jsr name
        jmp main
:       cmp #'3'
        bne @key
        jsr reset_all
        jmp main

; kind: A = 0 no name, 1 a guest's (no token), 2 registered
kind:   lda id
        beq @r
        ldx #7
        lda #0
:       ora id + 8,x
        dex
        bpl :-
        cmp #0
        beq @g
        lda #2
        rts
@g:     lda #1
@r:     rts

; --- GAMES AND HIGH SCORES ------------------------------------------------------
games:  lda #0
        sta gpage
@ask:   jsr cls
        jsr games_title
        lda #'U'                        ; GAMES: page, COOKIE
        sta mbuf
        lda gpage
        sta mbuf + 1
        sta wpage
        lda #10
        sta mlen
        lda #'V'
        jsr ask
        bcc :+
        jmp noanswer
:       lda rbuf + 5                    ; LIST: page, games, rows, rows x 38
        cmp #GROWS + 1
        bcs @bad
        sta grows
        tax
        lda #4
        clc
:       dex
        bmi :+
        adc #GROW
        bne :-
:       cmp rbuf
        bne @bad
        lda rbuf + 1
        bne @bad
        lda rbuf + 4
        sta gtotal
        ldx #0                          ; the rows kept, for the leaderboards
:       lda rbuf + 6,x
        sta glist,x
        inx
        cpx #GROWS * GROW
        bne :-
        jmp @draw
@bad:   jmp badanswer
@draw:  jsr cls
        jsr games_title
        lda gtotal                      ; pages: (games + 5) / 6, at least 1
        ldx #0
        sec
:       inx
        sbc #GROWS
        beq :+
        bcs :-
:       stx gpages
        ldx #0
        jsr at
        ldy #29
        sty cx
        lda gpage
        ldx gpages
        jsr put_page
        ldx #2
        jsr at
        lda #<s_ghead
        ldx #>s_ghead
        jsr puts
        lda grows
        bne :+
        ldx #4
        jsr at
        lda #<s_nogames
        ldx #>s_nogames
        jsr puts
:       lda #0
        sta gi
@row:   lda gi
        cmp grows
        bcs @rows
        asl                             ; screen row 4 + 2i
        adc #4
        tax
        jsr at
        ldy #1
        sty cx
        lda gi                          ; its letter, A-F
        clc
        adc #1
        jsr putc
        lda gi
        jsr grow_p
        ldy #4
        sty cx
        ldy #0                          ; GAME
        ldx #4
        jsr putf
        ldy #10
        sty cx
        ldy #4                          ; title
        ldx #16
        jsr putf
        ldy #28
        sty cx
        ldy #36                         ; ranked players
        jsr pnum
        inc gi
        bne @row
@rows:  lda #<s_gfoot
        ldx #>s_gfoot
        jsr foot
        jsr showmsg
@key:   jsr getkey
        cmp #K_STOP
        bne :+
        rts
:       cmp #'N'
        bne :+
        ldx gpage
        inx
        cpx gpages
        bcs @key
        stx gpage
        jmp @ask
:       cmp #'P'
        bne :+
        lda gpage
        beq @key
        dec gpage
        jmp @ask
:       sec
        sbc #'A'
        cmp grows
        bcs @key
        sta gsel
        jsr board
        jmp @draw

games_title:
        ldx #0
        jsr at
        lda #<s_games
        ldx #>s_games
        jsr puts
        ldx #0
        lda #COL_TTL
        jmp rowcol

; grow_p: p = the LIST row A (0-5) in glist
grow_p: tax
        lda #<glist
        sta p
        lda #>glist
        sta p + 1
:       dex
        bmi :+
        lda p
        clc
        adc #GROW
        sta p
        bcc :-
        inc p + 1
        bcs :-
:       rts

; --- a game's leaderboard -------------------------------------------------------
board:  lda #0
        sta bpage
@ask:   jsr cls
        jsr board_title
        lda #'Q'                        ; QUERY: GAME, page, NAME, COOKIE
        sta mbuf
        lda gsel
        jsr grow_p
        ldy #3
:       lda (p),y
        sta mbuf + 1,y
        dey
        bpl :-
        lda bpage
        sta mbuf + 5
        sta wpage
        ldx #7
:       lda id,x
        sta mbuf + 6,x
        dex
        bpl :-
        lda #22
        sta mlen
        lda #'P'
        jsr ask
        bcc :+
        jmp noanswer
:       lda rbuf + 6                    ; PAGE: page, ranked (2), rows, rows + 1 x 18
        cmp #BROWS + 1
        bcs @bad
        sta brows
        tax
        lda #5 + 18
        clc
:       dex
        bmi :+
        adc #18
        bne :-
:       cmp rbuf
        bne @bad
        lda rbuf + 1
        bne @bad
        lda rbuf + 4
        sta btotal
        lda rbuf + 5
        sta btotal + 1
        jmp @draw
@bad:   jmp badanswer
@draw:  jsr cls
        jsr board_title
        lda btotal                      ; pages: (ranked + 9) / 10, at least 1
        sta nv
        lda btotal + 1
        sta nv + 1
        ldx #0
@pg:    cpx #255                        ; (at most 255: QUERY's page is a byte)
        beq :+
        inx
        lda nv
        sec
        sbc #BROWS
        sta nv
        lda nv + 1
        sbc #0
        sta nv + 1
        bcc :+
        ora nv
        bne @pg
:       stx bpages
        ldx #0
        jsr at
        ldy #29
        sty cx
        lda bpage
        ldx bpages
        jsr put_page
        ldx #2                          ; RANK NAME WINS score other MATCH
        jsr at
        lda #<s_bhead
        ldx #>s_bhead
        jsr puts
        lda gsel
        jsr grow_p
        ldy #21
        sty cx
        ldy #20
        ldx #5
        jsr putf
        ldy #27
        sty cx
        ldy #28
        ldx #5
        jsr putf
        ldy #33
        sty cx
        lda #<s_match
        ldx #>s_match
        jsr puts
        ldx #2
        lda #COL_TTL
        jsr rowcol
        lda brows
        bne :+
        ldx #4
        jsr at
        lda #<s_nobody
        ldx #>s_nobody
        jsr puts
:       lda #<(rbuf + 7)
        sta bp
        lda #>(rbuf + 7)
        sta bp + 1
        lda #0
        sta gi
@row:   lda gi
        cmp brows
        bcs @own
        clc
        adc #4
        tax
        jsr show_row
        inc gi
        bne @row
@own:   lda bp                          ; the asker's own row, when ranked
        sta p
        lda bp + 1
        sta p + 1
        ldy #0
        lda (p),y
        iny
        ora (p),y
        beq @foot
        ldx #15
        jsr at
        lda #<s_you
        ldx #>s_you
        jsr puts
        ldx #16
        jsr show_row
@foot:  lda #<s_bfoot
        ldx #>s_bfoot
        jsr foot
        jsr showmsg
@key:   jsr getkey
        cmp #K_STOP
        bne :+
        rts
:       cmp #'N'
        bne :+
        ldx bpage
        inx
        cpx bpages
        bcs @key
        stx bpage
        jmp @ask
:       cmp #'P'
        bne :+
        lda bpage
        beq @key
        dec bpage
        jmp @ask
:       cmp #'R'
        bne @key
        lda gsel
        jsr grow_p
        ldy #3
:       lda (p),y
        sta rgame,y
        dey
        bpl :-
        lda #<s_qone
        ldx #>s_qone
        jsr do_reset
        jmp @ask

board_title:                            ; the title (16) and (GAME)
        ldx #0
        jsr at
        lda gsel
        jsr grow_p
        ldy #4
        ldx #16
        jsr putz
        lda #' '
        jsr putc
        lda #'('
        jsr putc
        ldy #0
        ldx #4
        jsr putf
        lda #')'
        jsr putc
        ldx #0
        lda #COL_TTL
        jmp rowcol

; show_row: the ROW at bp on screen row X; bp moves past it. The player's
; own name in its colour.
show_row:
        stx srow
        jsr at
        lda bp
        sta p
        lda bp + 1
        sta p + 1
        ldy #0
        sty cx
        jsr pnum                        ; rank
        ldy #6
        sty cx
        ldy #2
        ldx #8
        jsr putf                        ; NAME
        ldy #15
        sty cx
        ldy #10
        jsr pnum                        ; wins
        ldy #21
        sty cx
        ldy #12
        jsr pnum                        ; score
        ldy #27
        sty cx
        ldy #14
        jsr pnum                        ; other
        ldy #33
        sty cx
        ldy #16
        jsr pnum                        ; matches
        ldy #9                          ; the player's own name?
:       lda (p),y
        cmp id - 2,y
        bne @next
        dey
        cpy #2
        bcs :-
        lda id
        beq @next
        ldx srow
        lda #COL_ME
        jsr rowcol
@next:  lda bp
        clc
        adc #18
        sta bp
        bcc :+
        inc bp + 1
:       rts

; --- CHANGE NAME ----------------------------------------------------------------
name:   jsr cls
        ldx #0
        jsr at
        lda #<s_ntitle
        ldx #>s_ntitle
        jsr puts
        ldx #0
        lda #COL_TTL
        jsr rowcol
        ldx #2
        jsr at
        lda #<s_nhelp1
        ldx #>s_nhelp1
        jsr puts
        ldx #3
        jsr at
        lda #<s_nhelp2
        ldx #>s_nhelp2
        jsr puts
        lda #<s_nfoot
        ldx #>s_nfoot
        jsr foot
        ldx #0                          ; the name it has, to edit
        stx nlen
:       lda id,x
        sta nbuf,x
        beq :+
        inx
        stx nlen
        cpx #8
        bne :-
:       ldx nlen
        lda #0
:       cpx #8
        bcs @ed
        sta nbuf,x
        inx
        bne :-
@ed:    jsr nshow
@key:   jsr getkey
        cmp #K_STOP
        bne :+
        rts
:       cmp #K_DEL
        bne :+
        ldx nlen
        beq @key
        dex
        stx nlen
        lda #0
        sta nbuf,x
        beq @ed
:       cmp #K_RET
        beq @go
        jsr namechar
        bcs @key
        ldx nlen
        cpx #8
        bcs @key
        sta nbuf,x
        inc nlen
        bne @ed
@go:    lda nlen
        bne :+
        lda #<s_type
        ldx #>s_type
        jsr say
        jmp @key
:       jsr kind
        cmp #2
        bne @reg
        ldx #7                          ; registered: the same name, nothing to do
:       lda nbuf,x
        cmp id,x
        bne @ren
        dex
        bpl :-
        lda #<s_same
        ldx #>s_same
        jmp post
@ren:   ldx #7                          ; RENAME: new NAME, old NAME, token, COOKIE
:       lda id,x
        sta mbuf + 9,x
        lda id + 8,x
        sta mbuf + 17,x
        dex
        bpl :-
        lda #33
        bne @send
@reg:   lda #17                         ; REGISTER: NAME, COOKIE
@send:  sta mlen
        lda #'N'
        sta mbuf
        ldx #7
:       lda nbuf,x
        sta mbuf + 1,x
        dex
        bpl :-
        lda #$FF
        sta wpage
        lda #'K'
        jsr ask
        bcc :+
        lda #<s_noans
        ldx #>s_noans
        jsr say
        jmp @key
:       lda rbuf                        ; KEY: status, token
        cmp #10
        bne @bad
        lda rbuf + 3
        beq @ok
        cmp #1
        bne @bad
        lda #<s_taken
        ldx #>s_taken
        jsr say
        jmp @key
@bad:   lda #<s_badname
        ldx #>s_badname
        jsr say
        jmp @key
@ok:    ldx #7
:       lda nbuf,x
        sta id,x
        lda rbuf + 4,x
        sta id + 8,x
        dex
        bpl :-
        lda #<s_saving
        ldx #>s_saving
        jsr say
        jsr save_id
        bcs :+
        lda #<s_saved
        ldx #>s_saved
        jmp post
:       lda #<s_notsaved
        ldx #>s_notsaved
        jmp post

; nshow: the name being typed, the cursor after it
nshow:  ldx #6
        jsr at
        lda #<s_nlabel
        ldx #>s_nlabel
        jsr puts
        lda #0
        sta gi
@c:     ldx gi
        cpx nlen
        bne :+
        lda #$A0                        ; the cursor: a reversed space
        bne @put
:       bcc @ch
        lda #' '                        ; after the cursor: spaces (nbuf is 8)
        bne @put
@ch:    lda nbuf,x
        jsr ascsc
@put:   jsr putc
        inc gi
        lda gi
        cmp #9
        bne @c
        rts

; namechar: carry clear when A is A-Z, 0-9 or -
namechar:
        cmp #'-'
        beq @ok
        cmp #'0'
        bcc @no
        cmp #'9' + 1
        bcc @ok
        cmp #'A'
        bcc @no
        cmp #'Z' + 1
        bcs @no
@ok:    clc
        rts
@no:    sec
        rts

; --- RESET MY HISTORY -----------------------------------------------------------
reset_all:
        lda #0
        ldx #3
:       sta rgame,x
        dex
        bpl :-
        lda #<s_qall
        ldx #>s_qall
        ; falls into do_reset

; do_reset: the question A/X (Y/N), then RESET for rgame ($00s: every game);
; the outcome posted
do_reset:
        sta fo
        stx fo + 1
        jsr kind
        cmp #2
        beq :+
        lda #<s_noreg
        ldx #>s_noreg
        jmp post
:       lda fo
        ldx fo + 1
        jsr say
        ldx #MSGROW
        lda #COL_MSG
        jsr rowcol
        jsr getkey
        cmp #'Y'
        beq :+
        lda #<s_kept
        ldx #>s_kept
        jmp post
:       lda #'X'                        ; RESET: GAME, NAME, token, COOKIE
        sta mbuf
        ldx #3
:       lda rgame,x
        sta mbuf + 1,x
        dex
        bpl :-
        ldx #15
:       lda id,x
        sta mbuf + 5,x
        dex
        bpl :-
        lda #29
        sta mlen
        lda #$FF
        sta wpage
        lda #'Z'
        jsr ask
        bcc :+
        jmp noanswer
:       lda rbuf                        ; CLEARED: GAME, status, removed (2)
        cmp #8
        beq :+
        jmp badanswer
:       lda rbuf + 7
        beq @done
        cmp #1
        bne :+
        lda #<s_notyours
        ldx #>s_notyours
        jmp post
:       lda #<s_nogame
        ldx #>s_nogame
        jmp post
@done:  lda rbuf + 8
        sta msgv
        lda rbuf + 9
        sta msgv + 1
        lda #1
        sta msgn
        lda #<s_removed
        ldx #>s_removed
        jmp post

noanswer:
        lda #<s_noans
        ldx #>s_noans
        jmp post
badanswer:
        lda #<s_badans
        ldx #>s_badans
        jmp post

; =============================================================================
; The relay: one request, resent until its answer comes
; =============================================================================
; ask: mbuf (mlen bytes, the COOKIE last) to the relay until an answer of type
; A comes (and, unless wpage is $FF, with wpage as its first byte): carry
; clear, the datagram in rbuf (2 length bytes, then the message). A
; CHALLENGE's cookie is kept and the request sent again. Carry set: no
; answer (or no network).
ask:    sta want
        lda #<s_asking
        ldx #>s_asking
        jsr say
        jsr net_open
        bcs @none
        lda #TRIES
        sta tries
@send:  jsr send
        bcs @none
        lda #POLLS
        sta polls
@poll:  lda #<c_read
        ldx #>c_read
        jsr cmd
        bcs @none
        lda rlen
        cmp #3
        bcc @empty
        lda rbuf + 1
        bne @empty
        lda rbuf + 2
        cmp #'C'                        ; CHALLENGE: the cookie, then again
        bne @ans
        lda rbuf
        cmp #9
        bne @empty
        ldx #7
:       lda rbuf + 3,x
        sta cookie,x
        dex
        bpl :-
        dec tries
        bne @send
        beq @none
@ans:   cmp want
        bne @empty
        lda wpage
        cmp #$FF
        beq @got
        cmp rbuf + 3
        bne @empty
@got:   clc
        rts
@empty: jsr tick
        dec polls
        bne @poll
        dec tries
        bne @send
@none:  sec
        rts

; send: mbuf, the cookie in its last 8 bytes, as one datagram
send:   ldx #0
:       lda mbuf,x
        sta cbuf + 4,x
        inx
        cpx mlen
        bne :-
        txa                             ; the cookie: cbuf + 4 + mlen - 8 on
        sec
        sbc #4
        tax
        ldy #0
:       lda cookie,y
        sta cbuf,x
        inx
        iny
        cpy #8
        bne :-
        lda mlen
        clc
        adc #3
        sta cbuf
        lda #T_NET
        sta cbuf + 1
        lda #N_WRITE
        sta cbuf + 2
        lda handle
        sta cbuf + 3
        lda #<cbuf
        ldx #>cbuf
        jmp cmd

; net_open: the socket to the relay (three tries). Carry set: none.
net_open:
        lda handle_ok
        beq :+
        clc
        rts
:       lda #<c_ident                   ; IDENTIFY first (the first command after
        ldx #>c_ident                   ; the interface is switched on can fail)
        jsr cmd
        lda #3
        sta tries
@open:  lda #<c_open
        ldx #>c_open
        jsr dos
        bcc @ok
        jsr uci_reset
        dec tries
        bne @open
        sec
        rts
@ok:    lda rbuf
        sta handle
        sta c_read + 3
        sta c_close + 3
        lda #1
        sta handle_ok
        clc
        rts

net_close:
        lda handle_ok
        beq :+
        lda #<c_close
        ldx #>c_close
        jsr cmd
        lda #0
        sta handle_ok
:       rts

; =============================================================================
; VICX.ID and VICX.RLY
; =============================================================================
; load_id: VICX.ID into id, when it holds a name (A-Z 0-9 -, then $00s)
load_id:
        ldx #15
        lda #0
:       sta id,x
        dex
        bpl :-
        lda #$01                        ; to read
        sta c_ido + 3
        lda #<c_ido
        ldx #>c_ido
        jsr fopen
        bcs @r
        lda #0
        sta rlen
        lda #<c_idr                     ; (judged by its length: the status
        ldx #>c_idr                     ; comes after the data)
        jsr cmd
        lda rlen
        cmp #16
        bcc @cl
        ldx #0
@c:     lda rbuf,x
        beq @pad
        jsr namechar
        bcs @cl
        inx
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
@take:  ldx #15
:       lda rbuf,x
        sta id,x
        dex
        bpl :-
        lda #1
        sta idok
@cl:    jsr fclose
@r:     rts

; save_id: id to VICX.ID. Carry set: not written.
save_id:
        lda #$0A                        ; to write, anew
        sta c_ido + 3
        lda #<c_ido
        ldx #>c_ido
        jsr fopen
        bcs @r
        lda #20                         ; WRITE_DATA: 2 bytes, then the data
        sta cbuf
        lda #T_DOS
        sta cbuf + 1
        lda #$05
        sta cbuf + 2
        lda #0
        sta cbuf + 3
        sta cbuf + 4
        ldx #15
:       lda id,x
        sta cbuf + 5,x
        dex
        bpl :-
        lda #<cbuf
        ldx #>cbuf
        jsr dos
        php
        jsr fclose
        plp
        bcs @r
        lda #1
        sta idok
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

; rbuf (rlen bytes) as host[:port] into c_open, or nothing changed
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
        lda #<::RM_PORT                   ; no port: the built-in one
        sta rl_p
        lda #>::RM_PORT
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

; fopen: the file of the open command A/X opened at the root of /SD, else
; /Usb0, else /Usb1, else in the home folder. Carry set: none opened.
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

; dos: the command A/X; carry set unless it ended with status 00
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
; The command interface
; =============================================================================
; cmd: the command at A/X (its length, then its bytes) to its end: the reply
; in rbuf (rlen bytes), the status in sbuf (ASCII, ended by 0). Carry set:
; no end in some 20 s (aborted).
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
        jsr uci_reset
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

; uci_reset: anything pending aborted, the error cleared, idle (a while at most)
uci_reset:
        lda #C_ABORT | C_CLRERR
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

; =============================================================================
; The keyboard and the clock
; =============================================================================
; getkey: waits for a key pressed now (A: ASCII A-Z 0-9 - space, K_DEL,
; K_RET, K_STOP)
getkey: jsr tick
        jsr scan
        cmp lastk
        beq getkey
        sta lastk
        cmp #0
        beq getkey
        rts

; scan: the key down now (the first in the matrix that is one of the keys
; getkey knows), 0 none
scan:   ldy #7
@row:   lda kmask,y
        sta $DC00
        lda $DC01
        eor #$FF
        beq @nx
        sta kbits
        ldx #7
@col:   asl kbits
        bcc @nc
        stx kcol
        tya
        asl
        asl
        asl
        ora kcol
        tax
        lda ktab,x
        bne @r
        ldx kcol
@nc:    dex
        bpl @col
@nx:    dey
        bpl @row
        lda #0
@r:     pha
        lda #$FF
        sta $DC00
        pla
        rts

; tick: until the raster line's low byte is next 0 (twice a frame: about
; 10 ms PAL, 8 ms NTSC)
tick:   lda $D012
        beq tick
:       lda $D012
        bne :-
        rts

; =============================================================================
; Text
; =============================================================================
cls:    ldx #0
:       lda #' '
        sta SCR,x
        sta SCR + $100,x
        sta SCR + $200,x
        sta SCR + $2E8,x
        lda #COL_TXT
        sta COLR,x
        sta COLR + $100,x
        sta COLR + $200,x
        sta COLR + $2E8,x
        inx
        bne :-
        rts

; at: q = screen row X, column 0
at:     lda rowl,x
        sta q
        lda rowh,x
        sta q + 1
        lda #0
        sta cx
        rts

; rowcol: colour A for the 40 characters of row X
rowcol: pha
        lda rowl,x
        sta p
        lda rowh,x
        sec
        sbc #>SCR
        clc
        adc #>COLR
        sta p + 1
        pla
        ldy #39
:       sta (p),y
        dey
        bpl :-
        rts

; puts: the screen codes at A/X, to their 0
puts:   sta p
        stx p + 1
        lda #0
        sta si
@l:     ldy si
        lda (p),y
        beq @r
        jsr putc
        inc si
        bne @l
@r:     rts

; putc: screen code A at the cursor (Y changed)
putc:   ldy cx
        sta (q),y
        inc cx
        rts

; putf: X ASCII characters from (p) + Y ($00 a space)
putf:   sty fi
        stx fn
@l:     ldy fi
        lda (p),y
        jsr ascsc
        jsr putc
        inc fi
        dec fn
        bne @l
        rts

; putz: as putf, to the first $00
putz:   sty fi
        stx fn
@l:     ldy fi
        lda (p),y
        beq @r
        jsr ascsc
        jsr putc
        inc fi
        dec fn
        bne @l
@r:     rts

; ascsc: ASCII A as a screen code (lower case as upper, others as ?)
ascsc:  cmp #0
        bne :+
        lda #' '
        rts
:       cmp #' '
        bcc @q
        cmp #$7F
        bcs @q
        cmp #$60
        bcc :+
        sbc #$20
:       cmp #$40
        bcc :+
        sbc #$40
:       rts
@q:     lda #'?'
        rts

; say: the message A/X on the message line, now
say:    pha
        txa
        pha
        ldx #MSGROW
        jsr at
        lda #' '
        ldy #39
:       sta (q),y
        dey
        bpl :-
        ldx #MSGROW
        lda #COL_MSG
        jsr rowcol
        pla
        tax
        pla
        jmp puts

; post: the message A/X for the next screen (showmsg)
post:   sta msg
        stx msg + 1
        rts

; showmsg: the posted message, with its number (msgn), then forgotten
showmsg:
        lda msg + 1
        beq @r
        ldx msg + 1
        lda msg
        jsr say
        lda msgn
        beq :+
        lda msgv
        sta nv
        lda msgv + 1
        sta nv + 1
        jsr numl
:       lda #0
        sta msg + 1
        sta msgn
@r:     rts

; foot: the screen codes A/X on the last row, in their colour
foot:   pha
        txa
        pha
        ldx #24
        jsr at
        pla
        tax
        pla
        jsr puts
        ldx #24
        lda #COL_KEY
        jmp rowcol

; put_page: "PAGE n/m": page A (from 0) of X
put_page:
        stx pgs
        clc
        adc #1
        sta nv
        lda #0
        sta nv + 1
        lda #<s_page
        ldx #>s_page
        jsr puts
        jsr numl
        lda #'/'
        jsr putc
        lda pgs
        sta nv
        lda #0
        sta nv + 1
        jmp numl

; pnum: the 16-bit number at (p) + Y, in 5 columns
pnum:   lda (p),y
        sta nv
        iny
        lda (p),y
        sta nv + 1
        ; falls into num5

; num5: nv in 5 columns, right-aligned
num5:   jsr digits
        ldx #0
:       lda dbuf,x
        jsr putc
        inx
        cpx #5
        bne :-
        rts

; numl: nv, its digits only
numl:   jsr digits
        ldx #0
:       lda dbuf,x
        cmp #' '
        bne :+
        inx
        bne :-
:       lda dbuf,x
        jsr putc
        inx
        cpx #5
        bne :-
        rts

; digits: nv as 5 screen codes in dbuf, leading zeros as spaces (nv is used up)
digits: ldx #0
@pow:   lda #'0'
        sta dbuf,x
@sub:   lda nv
        sec
        sbc powl,x
        tay
        lda nv + 1
        sbc powh,x
        bcc @next
        sta nv + 1
        sty nv
        inc dbuf,x
        bne @sub
@next:  inx
        cpx #5
        bne @pow
        ldx #0
:       lda dbuf,x
        cmp #'0'
        bne :+
        lda #' '
        sta dbuf,x
        inx
        cpx #4
        bne :-
:       rts

; put_host: the relay as host:port (as much of the host as fits)
put_host:
        lda #<c_host
        sta p
        lda #>c_host
        sta p + 1
        ldy #0
@c:     lda (p),y
        beq @port
        sty fi
        jsr ascsc
        jsr putc
        ldy fi
        iny
        cpy #26
        bne @c
@port:  lda #':'
        jsr putc
        lda c_open + 3
        sta nv
        lda c_open + 4
        sta nv + 1
        jmp numl

put_idname:
        lda #<id
        sta p
        lda #>id
        sta p + 1
        ldy #0
        ldx #8
        jmp putf

; put_token: the token as 16 hex digits
put_token:
        ldx #0
:       lda id + 8,x
        lsr
        lsr
        lsr
        lsr
        jsr hexd
        lda id + 8,x
        and #$0F
        jsr hexd
        inx
        cpx #8
        bne :-
        rts
hexd:   cmp #10
        bcc :+
        sbc #9                          ; 10-15: A-F, screen codes 1-6
        jmp putc
:       ora #'0'
        jmp putc

; =============================================================================
; Data
; =============================================================================
regl:   .byte <$DC00, <$DC02, <$DC03, <$DD02, <$DD00, <$D011, <$D016, <$D018
        .byte <$D020, <$D021, <$D015, <$D01A
regh:   .byte >$DC00, >$DC02, >$DC03, >$DD02, >$DD00, >$D011, >$D016, >$D018
        .byte >$D020, >$D021, >$D015, >$D01A
NREGS = * - regh

rowl:   .repeat 25, i
        .byte <(SCR + 40 * i)
        .endrepeat
rowh:   .repeat 25, i
        .byte >(SCR + 40 * i)
        .endrepeat
powl:   .byte <10000, <1000, <100, <10, <1
powh:   .byte >10000, >1000, >100, >10, >1

kmask:  .byte $FE, $FD, $FB, $F7, $EF, $DF, $BF, $7F
ktab:   .byte K_DEL, K_RET, 0, 0, 0, 0, 0, 0             ; row 0
        .byte "3WA4ZSE", 0                                ; 1 (left shift)
        .byte "5RD6CFTX"                                  ; 2
        .byte "7YG8BHUV"                                  ; 3
        .byte "9IJ0MKON"                                  ; 4
        .byte 0, "PL-", 0, 0, 0, 0                        ; 5 (+ P L - . : @ ,)
        .byte 0, 0, 0, 0, 0, 0, 0, 0                      ; 6
        .byte "1", 0, 0, "2 ", 0, "Q", K_STOP             ; 7

dirl:   .byte <c_sd, <c_usb0, <c_usb1, <c_home
dirh:   .byte >c_sd, >c_usb0, >c_usb1, >c_home
c_sd:   .byte 5, T_DOS, $11, "/SD"      ; DOS: change folder
c_usb0: .byte 7, T_DOS, $11, "/Usb0"
c_usb1: .byte 7, T_DOS, $11, "/Usb1"
c_home: .byte 2, T_DOS, $17             ; DOS: the home folder
c_ido:  .byte 10, T_DOS, $02, $01, "VICX.ID"   ; open (mode: to read / to write anew)
c_idr:  .byte 4, T_DOS, $04, 16, 0      ; read 16
c_rlo:  .byte 11, T_DOS, $02, $01, "VICX.RLY"
c_rlr:  .byte 4, T_DOS, $04, RLY_MAX, 0
c_fclose: .byte 2, T_DOS, $03
c_ident: .byte 2, T_NET, N_IDENT
c_read: .byte 5, T_NET, N_READ, 0, 250, 0
c_close: .byte 3, T_NET, N_CLOSE, 0
.assert .strlen(RM_HOST) >= 1 .and .strlen(RM_HOST) <= HOSTMAX, error, "RM_HOST: 1-63 characters"
c_open: .byte .strlen(RM_HOST) + 5, T_NET, N_UDP, <::RM_PORT, >::RM_PORT
c_host: .byte RM_HOST, 0                ; (VICX.RLY's, if there is one)
        .res HOSTMAX - .strlen(RM_HOST), 0

kindl:  .byte <s_k0, <s_k1, <s_k2
kindh:  .byte >s_k0, >s_k1, >s_k2

s_title:   rm_sc "RELAY MANAGER"
s_reading: rm_sc "READING VICX.ID"
s_relay:   rm_sc "RELAY  "
s_name:    rm_sc "NAME   "
s_noname:  rm_sc "(NONE YET)"
s_k0:      rm_sc "CHOOSE A NAME TO PLAY UNDER"
s_k1:      rm_sc "A GUEST: NOT REGISTERED"
s_k2:      rm_sc "REGISTERED"
s_token:   rm_sc "TOKEN  "
s_m1:      rm_sc " 1  GAMES AND HIGH SCORES"
s_m2:      rm_sc " 2  CHANGE NAME"
s_m3:      rm_sc " 3  RESET MY HISTORY IN EVERY GAME"
s_mfoot:   rm_sc "RUN/STOP  BACK TO THE GAME"
s_nouci:   rm_sc "TURN THE COMMAND INTERFACE ON"
s_games:   rm_sc "GAMES ON THE RELAY"
s_ghead:   rm_sc "    CODE  TITLE              PLAYERS"
s_nogames: rm_sc "NO GAMES"
s_gfoot:   rm_sc "A-F SCORES  N/P PAGE  RUN/STOP BACK"
s_page:    rm_sc "PAGE "
s_bhead:   rm_sc "RANK  NAME      WINS"
s_match:   rm_sc "MATCH"
s_nobody:  rm_sc "NOBODY HAS A RECORDED MATCH YET"
s_you:     rm_sc "YOU"
s_bfoot:   rm_sc "N/P PAGE  R RESET MINE  RUN/STOP BACK"
s_ntitle:  rm_sc "CHANGE NAME"
s_nhelp1:  rm_sc "1-8 LETTERS, DIGITS AND -"
s_nhelp2:  rm_sc "A REGISTERED NAME KEEPS ITS SCORES"
s_nfoot:   rm_sc "RETURN OK  DEL BACK  RUN/STOP CANCEL"
s_nlabel:  rm_sc "NAME   "
s_type:    rm_sc "TYPE A NAME FIRST"
s_same:    rm_sc "THAT IS YOUR NAME ALREADY"
s_taken:   rm_sc "TAKEN: TRY ANOTHER NAME"
s_badname: rm_sc "THE RELAY DOES NOT ALLOW THAT NAME"
s_saving:  rm_sc "SAVING VICX.ID"
s_saved:   rm_sc "DONE, SAVED IN VICX.ID"
s_notsaved: rm_sc "DONE, BUT VICX.ID WAS NOT SAVED"
s_qall:    rm_sc "RESET YOUR HISTORY IN EVERY GAME? Y/N"
s_qone:    rm_sc "RESET YOUR HISTORY IN THIS GAME? Y/N"
s_noreg:   rm_sc "ONLY A REGISTERED NAME HAS A HISTORY"
s_kept:    rm_sc "NOTHING CHANGED"
s_removed: rm_sc "RESULTS REMOVED: "
s_notyours: rm_sc "THE RELAY DOES NOT KNOW THIS NAME+TOKEN"
s_nogame:  rm_sc "THE RELAY HAS NO SUCH GAME"
s_asking:  rm_sc "ASKING THE RELAY"
s_noans:   rm_sc "NO ANSWER FROM THE RELAY"
s_badans:  rm_sc "THE RELAY'S ANSWER MADE NO SENSE"

; --- variables ----------------------------------------------------------------
id:      .res 16                        ; VICX.ID: NAME, token
idok:    .res 1                         ; 1: VICX.ID read or written
uci:     .res 1
zsave:   .res 4
rsave:   .res NREGS
lastk:   .res 1
kbits:   .res 1
kcol:    .res 1
cx:      .res 1
si:      .res 1
fi:      .res 1
fn:      .res 1
nv:      .res 2
dbuf:    .res 5
pgs:     .res 1
msg:     .res 2
msgn:    .res 1
msgv:    .res 2
handle:  .res 1
handle_ok: .res 1
cookie:  .res 8
want:    .res 1
wpage:   .res 1
tries:   .res 1
polls:   .res 1
mlen:    .res 1
mbuf:    .res 40
clen:    .res 1
wt:      .res 1
rlen:    .res 1
sbuf:    .res 16
cbuf:    .res 48
rbuf:    .res 256
fo:      .res 2
di:      .res 1
rl_s:    .res 1
rl_n:    .res 1
rl_p:    .res 2
rl_q:    .res 2
gpage:   .res 1
gpages:  .res 1
gtotal:  .res 1
grows:   .res 1
gsel:    .res 1
gi:      .res 1
glist:   .res GROWS * GROW
bpage:   .res 1
bpages:  .res 1
btotal:  .res 2
brows:   .res 1
bp:      .res 2
srow:    .res 1
rgame:   .res 4
nbuf:    .res 8
nlen:    .res 1

.endscope
