# Records demo/spotifly.gif with made-up data:  vhs demo/demo.tape  (from the repo root)

Output demo/spotifly.gif

Require spotifly
Set Shell bash
Set FontSize 16
Set Width 1100
Set Height 740
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 60ms

Hide
Type "export DEMO=$(mktemp -d) && python3 demo/fake_home.py $DEMO && cd $DEMO && export HOME=$DEMO SPOTIFLY_EXPORTS=exports PS1='$ ' && clear"
Enter
Sleep 1s
Show

Sleep 600ms
Type "spotifly"
Sleep 400ms
Enter
Sleep 6s
