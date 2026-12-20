10 rem c64 relay: a game's leaderboard from basic
20 rem an ultimate with the command interface on. docs/guide.md: the messages
30 h$="arena.nebulasleuth.com":pt=6465:g$="racr":rem the relay, the game
40 c=57116:d=57117:r=57118:s=57119:rem the command interface, $df1c-$df1f
50 def fn w(o)=asc(mid$(m$,o))+256*asc(mid$(m$,o+1)):rem a word in m$
60 z$="":for i=1 to 8:z$=z$+chr$(0):next
70 print chr$(147);"leaderboard ";g$;" on ";h$
80 if peek(d)<>201 then print "turn the command interface on":end
90 poke c,12:rem abort, clear the error
100 a$=chr$(3)+chr$(1):gosub 900:rem identify (the first command can fail)
110 a$=chr$(3)+chr$(8)+chr$(pt and 255)+chr$(int(pt/256))+h$+chr$(0):gosub 900
120 if left$(s$,2)<>"00" then print "no network: ";s$:end
130 k=asc(d$):rem the socket
140 rem query: q, the game, page 0, a name (none), the cookie (none yet)
150 q$="q"+g$+chr$(0)+z$+z$:t=0
200 t=t+1:if t>8 then print "no answer from the relay":goto 800
210 a$=chr$(3)+chr$(17)+chr$(k)+q$:gosub 900:rem write
220 for w=1 to 30
230 a$=chr$(3)+chr$(16)+chr$(k)+chr$(250)+chr$(0):gosub 900:rem read
240 if len(d$)<3 then 290
250 l=asc(d$)+256*asc(mid$(d$,2)):if l=0 then 290
260 m$=mid$(d$,3,l):y$=left$(m$,1)
270 if y$="c" and l=9 then q$=left$(q$,14)+mid$(m$,2,8):goto 200:rem challenge
280 if y$="p" then 400
285 if y$="r" then print "refused, reason";asc(mid$(m$,2)):goto 800
290 next w:goto 200
400 rem page: page, players (2), rows, then rows of 18
410 n=asc(mid$(m$,5)):print fn w(3);"ranked players":print
420 print "rank name     wins score other games"
425 if n=0 then 800:rem (for runs once even for none)
430 for i=0 to n-1:o=6+18*i:nm$=""
440 for j=0 to 7:ch$=mid$(m$,o+2+j,1)
450 if ch$<>chr$(0) then nm$=nm$+ch$
460 next j
470 print fn w(o);tab(5);nm$;tab(14);fn w(o+10);tab(20);fn w(o+12);tab(26);fn w(o+14);tab(32);fn w(o+16)
480 next i
800 a$=chr$(3)+chr$(9)+chr$(k):gosub 900:end:rem close the socket
900 rem the command a$ to the command interface: the reply in d$, the status in s$
910 for i=1 to len(a$):poke d,asc(mid$(a$,i)):next
920 poke c,1
930 if peek(c) and 1 then 930
940 if (peek(c) and 48)=16 then 930
950 d$="":s$=""
960 if peek(c) and 128 then d$=d$+chr$(peek(r)):goto 960
970 if peek(c) and 64 then s$=s$+chr$(peek(s)):goto 970
980 if peek(c) and 48 then poke c,2
990 return
