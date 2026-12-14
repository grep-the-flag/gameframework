"""H7, the scripted player (M3-Task-Plan.md, "How each orchestration task is verified"; Task 19):
what `test_playthrough.py` plays the demo event with.

- `machine.py` and the Dockerfile: the players' machine, a container on the players' network. Every
  request and every SSH login of the play-through starts there.
- `person.py`: somebody who sits at it. One person is one browser with a session of its own.
- `board.py`: how a person finds the moves of the slide puzzle.
- `event.py`: the staff and the players, and what each of them does in the event.
- `look.py`: what a test looks at from outside to see what became of it. It changes nothing.
- `secret.py`: a key or a flag in the hands of a test, which no failure prints.
- `released.py`: the two games as they were released, and their images.
- `clearing.py`: what is done behind a run that did not come to its end.
"""
