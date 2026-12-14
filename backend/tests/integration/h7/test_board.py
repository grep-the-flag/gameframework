"""The search finds moves the game accepts. Every move is made here by the game's rule, a tile next
to the gap moves into it, and not by anything the search knows of itself."""

import random

import pytest

from .board import BATCH, GOAL, SIZE, requests, solve


def played(tiles: list[int], moves: list[int]) -> tuple[int, ...]:
    """The board after the moves, each checked."""
    board = list(tiles)
    for tile in moves:
        at, gap = board.index(tile), board.index(0)
        distance = abs(at // SIZE - gap // SIZE) + abs(at % SIZE - gap % SIZE)
        assert distance == 1, f"tile {tile} is not next to the gap"
        board[at], board[gap] = 0, tile
    return tuple(board)


def drawn(seed: int) -> list[int]:
    """A board as the game draws one: any order of the tiles that can be solved at all."""
    chance = random.Random(seed)
    while True:
        board = list(range(SIZE * SIZE))
        chance.shuffle(board)
        tiles = [tile for tile in board if tile]
        disorder = sum(a > b for n, a in enumerate(tiles) for b in tiles[n + 1 :])
        if (disorder + board.index(0) // SIZE) % 2 == 1:
            return board


@pytest.mark.parametrize("seed", range(12))
def test_the_moves_solve_the_board(seed: int) -> None:
    board = drawn(seed)
    assert played(board, solve(board)) == GOAL


def test_a_solved_board_needs_no_move() -> None:
    assert solve(list(GOAL)) == []


def test_the_moves_go_out_in_requests_the_game_takes_each_from_where_the_last_one_ended() -> None:
    """The game takes at most 64 tiles in one request, and only one that starts at its own count."""
    moves = [n % 15 + 1 for n in range(150)]

    sent = list(requests(7, moves))

    assert [request["from"] for request in sent] == [7, 7 + BATCH, 7 + 2 * BATCH]
    assert [tile for request in sent for tile in request["tiles"]] == moves
    assert all(0 < len(request["tiles"]) <= BATCH for request in sent)


def test_no_move_is_no_request() -> None:
    assert list(requests(3, [])) == []
