"""Signoff checks shared by every target: parasitic artifacts and static timing.

A target supplies files (netlist, SDC, SPEF, Liberty per corner, optional
LEFs) and gets the same checks, run by the same OpenSTA script and judged by
the same rules, whichever flow produced the layout.
"""
