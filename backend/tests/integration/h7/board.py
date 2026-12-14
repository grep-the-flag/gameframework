"""How a person finds the moves of the slide puzzle: a 4x4 board, its tiles by place, 0 for the gap.

The search is the one the game's own repository wins with (`ci/solve.py`), taken over because that
script speaks to the game past the proxy. It looks for a short way and not for the shortest: most
boards take some 75 moves and a fraction of a second."""

import heapq
from collections.abc import Iterator
from typing import TypedDict

SIZE = 4
GOAL = (*range(1, SIZE * SIZE), 0)
# The most tiles the game takes in one request.
BATCH = 64
# How much more the distance to the goal counts than the way so far.
WEIGHT = 3

Moves = TypedDict("Moves", {"from": int, "tiles": list[int]})


def _steps(tile: int, place: int) -> int:
    """How far a tile is from where it belongs."""
    row, column = divmod(tile - 1, SIZE)
    return abs(row - place // SIZE) + abs(column - place % SIZE)


NEAR = [[p for p in range(SIZE * SIZE) if _steps(p + 1, gap) == 1] for gap in range(SIZE * SIZE)]


def solve(tiles: list[int]) -> list[int]:
    """The tiles to move, one after the other. For a board that can be solved, as the game's are."""
    start = tuple(tiles)
    far = sum(_steps(tile, place) for place, tile in enumerate(start) if tile)
    came: dict[tuple[int, ...], tuple[tuple[int, ...], int]] = {}
    cost = {start: 0}
    waiting = [(WEIGHT * far, 0, far, start)]
    while True:
        _, so_far, far, board = heapq.heappop(waiting)
        if board == GOAL:
            break
        gap = board.index(0)
        for place in NEAR[gap]:
            tile = board[place]
            cells = list(board)
            cells[gap], cells[place] = tile, 0
            after = tuple(cells)
            if after not in cost or so_far + 1 < cost[after]:
                cost[after] = so_far + 1
                came[after] = (board, tile)
                left = far + _steps(tile, gap) - _steps(tile, place)
                heapq.heappush(waiting, (so_far + 1 + WEIGHT * left, so_far + 1, left, after))
    moved: list[int] = []
    while board != start:
        board, tile = came[board]
        moved.append(tile)
    return moved[::-1]


def requests(made: int, moves: list[int]) -> Iterator[Moves]:
    """The moves as the game takes them, each request from the count the one before ended at."""
    for at in range(0, len(moves), BATCH):
        yield {"from": made + at, "tiles": moves[at : at + BATCH]}
