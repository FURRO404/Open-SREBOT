"""Autolog: follow every SQB replay from the stream and post scoreboards.

ingest    replay batches from the websocket: save, build context, queue
dispatch  the queue and worker, guild/channel mapping, channel pruning
post      render and send one game's scoreboard, its buttons, point diffs
store     stats tables, comps, match summaries, replay files and helpers

Each module only imports from the ones below it in this list.
"""
