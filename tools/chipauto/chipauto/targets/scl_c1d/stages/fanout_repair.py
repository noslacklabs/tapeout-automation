"""Weighted signal fanout repair for OpenROAD placement."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable

from chipauto.stages.library_model import LibraryParseError, parse_liberty


def fanout_table_tcl(liberty_paths: Iterable[Path], *, buffer_cell: str | None = None) -> str:
    """Use the largest sink load and smallest driver limit across corners."""
    loads, limits = {}, {}
    buffer_pins = set()
    for path in liberty_paths:
        for cell in parse_liberty(path).cells.values():
            if cell.name == buffer_cell:
                inputs = [p.name for p in cell.pins.values() if p.direction == "input"]
                outputs = [p.name for p in cell.pins.values() if p.direction == "output"]
                if len(inputs) != 1 or len(outputs) != 1:
                    raise LibraryParseError(f"expected one input and one output on {buffer_cell}")
                buffer_pins.add((inputs[0], outputs[0]))
            for pin in cell.pins.values():
                key = f"{cell.name}/{pin.name}"
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*/[A-Za-z_][A-Za-z0-9_]*", key):
                    raise LibraryParseError(f"unsafe fanout pin name {key!r}")
                if pin.direction == "input" and pin.fanout_load is not None:
                    loads[key] = max(loads.get(key, pin.fanout_load), pin.fanout_load)
                if pin.direction == "output" and pin.max_fanout is not None:
                    limits[key] = min(limits.get(key, pin.max_fanout), pin.max_fanout)

    lines = [f"set FO_LOAD({key}) {value}" for key, value in sorted(loads.items())]
    lines.extend(f"set FO_MAX({key}) {value}" for key, value in sorted(limits.items()))
    if buffer_cell is not None:
        if len(buffer_pins) != 1:
            raise LibraryParseError(f"missing or inconsistent buffer pins for {buffer_cell}")
        bufin, bufout = buffer_pins.pop()
        lines.extend((f"set FO_BUF_IN {bufin}", f"set FO_BUF_OUT {bufout}"))
    return "".join(line + "\n" for line in lines)


FANOUT_REPAIR_TCL = r"""
proc fo_key {it} {
  return "[[[$it getInst] getMaster] getName]/[[$it getMTerm] getName]"
}

proc fo_sinks {net} {
  global FO_LOAD
  set total 0.0
  set sinks {}
  foreach it [$net getITerms] {
    if {![$it isInputSignal]} { continue }
    set key [fo_key $it]
    set load [expr {[info exists FO_LOAD($key)] ? $FO_LOAD($key) : 1.0}]
    set total [expr {$total + $load}]
    lappend sinks [list $load $it]
  }
  return [list $total $sinks]
}

proc repair_fanout_load {buf bufin bufout clocks} {
  global block FO_LOAD FO_MAX
  set inserted 0
  set cost $FO_LOAD($buf/$bufin)
  foreach net [$block getNets] {
    set name [$net getName]
    if {[lsearch -exact $clocks $name] >= 0 || [$net getSigType] ne "SIGNAL"} { continue }
    set driver [$net getFirstOutput]
    if {$driver eq "NULL"} { continue }
    set key [fo_key $driver]
    if {![info exists FO_MAX($key)]} { continue }
    set limit [expr {$FO_MAX($key) + 1e-6}]  ;# sums of decimal loads are not exact
    lassign [fo_sinks $net] total sinks
    while {$total > $limit} {
      if {![info exists FO_MAX($buf/$bufout)]} { break }
      set group {}
      set moved 0.0
      foreach sink [lsort -real -decreasing -index 0 $sinks] {
        lassign $sink load it
        if {$moved + $load > $FO_MAX($buf/$bufout)} { continue }
        set moved [expr {$moved + $load}]
        lappend group $it
        if {$total - $moved + $cost <= $limit} { break }
      }
      if {$moved <= $cost} { break }
      set pins {}
      foreach it $group {
        set pin [get_pins "[[$it getInst] getName]/[[$it getMTerm] getName]"]
        if {[llength $pin] != 1} { break }
        lappend pins [lindex $pin 0]
      }
      if {[llength $pins] != [llength $group]} { break }
      if {[catch {insert_buffer -buffer_cell $buf -load_pins $pins -buffer_name fanload} reason]} {
        puts "fanout: $reason"
        break
      }
      set previous $total
      lassign [fo_sinks $net] total sinks
      if {$total >= $previous} { break }
      incr inserted
    }
    if {$total > $limit} { puts "fanout repair cannot fix $name" }
  }
  puts "fanout repair inserted $inserted buffers"
}
"""
