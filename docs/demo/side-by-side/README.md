# Two agents beside a person

`demo.mp4` is the whole take with captions. `demo.gif` holds its main parts for the README, and `poster.png` is one frame.

What you see:

1. The person types a letter in Notepad. Agent A fills in orders in a Windows Forms app and Agent B a guest list in
   Chrome, both behind Notepad and at the same time.
2. Agent A asks whether it may draw on the screen. The person says yes, and it marks three controls. Agent B goes on.
3. The person presses *Take over* on Agent B's badge, adds a guest and presses *Hand back*. Agent B looks at the window
   and goes on.

How it was made:

- It ran on a Windows desktop of GitHub Actions that nobody used, with Overshoulder 0.2.0: the gateway and the watchdog as
  the programs they are, and two clients over MCP.
- No AI chose the steps. The agents follow a script and send each row with the `steps` tool. The person's keys and mouse
  come from a separate process that sends them to Windows like a keyboard and a mouse.
- When the take was over, the script compared the letter in Notepad with the one it had typed. No character was missing.
- Overshoulder hides its badges, outlines, pointers and marks from every picture of the screen. For this recording only,
  that was switched off, or the film would not show them.
- The captions were added afterwards. Nothing is sped up. The GIF leaves parts out.
