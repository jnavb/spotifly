# Records demo/spotifly.gif against a made-up Spotify:  vhs demo/demo.tape  (from the repo root)

Output demo/spotifly.gif

Require spotifly
Set Shell bash
Set FontSize 16
Set Width 1100
Set Height 470
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 50ms

Hide
Type "export DEMO=$(mktemp -d) SPOTIFLY_CORE=$PWD/demo/fake_engine.py && python3 demo/fake_home.py $DEMO && cd $DEMO && export HOME=$DEMO SPOTIFLY_EXPORTS=exports PS1='$ ' && clear"
Enter
Sleep 1s
Show

Sleep 500ms
Type "spotifly export old"
Sleep 400ms
Enter
Sleep 7s

Hide
Type "clear"
Enter
Sleep 300ms
Show

Sleep 300ms
Type "spotifly import exports/old.json --to new"
Sleep 400ms
Enter
Sleep 13s
