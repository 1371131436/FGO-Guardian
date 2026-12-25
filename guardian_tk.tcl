namespace eval ::guardian {
    variable base [file dirname [info script]]
    variable channel [file join $base runtime p3]
    file mkdir $channel
    proc tree {w} {
        set rows {}
        if {[winfo ismapped $w]} {
            set title {}
            catch {set title [$w cget -text]}
            set handler [string range [bind $w <Button-1>] 0 75]
            lappend rows [list $w [winfo class $w] [winfo rootx $w] [winfo rooty $w] [winfo width $w] [winfo height $w] $title $handler]
        }
        foreach child [winfo children $w] {lappend rows {*}[tree $child]}
        return $rows
    }
    proc json_quote {s} {
        set out \"
        foreach c [split $s ""] {
            scan $c %c n
            if {$n < 32 || $n == 34 || $n == 92 || $n == 8232 || $n == 8233} {
                append out [format {\u%04x} $n]
            } else {
                append out $c
            }
        }
        append out \"
        return $out
    }
    proc v2_guard {} {
        variable base
        if {[file exists [file join $base runtime stop]]} {error stopped}
    }
    proc v2_entry {rows panels} {
        if {[llength $panels] > 1} {error ambiguous}
        if {![llength $panels]} {return {}}
        set a [lindex $panels 0]
        set matches {}
        foreach row $rows {
            lassign $row w cls x y
            if {$cls eq "Entry" && abs($y-[winfo rooty $a]) < 20 && abs($x-[winfo rootx $a]-90) < 20} {
                lappend matches $w
            }
        }
        if {[llength $matches] > 1} {error ambiguous}
        return [lindex $matches 0]
    }
    proc v2_dispatch {op} {
        if {$op eq "v2:version"} {return V2}
        if {$op ni {v2:status v2:cancel}} {v2_guard}
        set rows [tree .]
        set panels {}
        set starts {}
        set confirm {}
        set cancel {}
        set popups {}
        set connected false
        foreach row $rows {
            lassign $row w cls x y width height label
            if {[string first "MuMuApi已连接" $label] >= 0} {set connected true}
            if {$cls eq "Label"} {
                if {$label eq "刷本次数"} {lappend panels $w}
                if {[string match *startScript* [bind $w <Button-1>]]} {lappend starts $w}
            }
            if {$cls eq "Button" && [string match .!assistreport* $w]} {
                if {$label eq "确认开始"} {lappend confirm $w}
                if {$label eq "返回设置"} {lappend cancel $w}
            }
            if {$op eq "v2:status" && $w ne "." && [winfo toplevel $w] eq $w} {
                lappend popups [format {{"path":%s,"title":%s}} [json_quote $w] [json_quote [wm title $w]]]
            }
        }
        switch -exact -- $op {
            v2:status {
                set count null
                set open false
                set e [v2_entry $rows $panels]
                if {$e ne ""} {set open true; set count [json_quote [$e get]]}
                set dialog [expr {[llength $confirm] ? "true" : "false"}]
                return [format {{"connected":%s,"panel_open":%s,"count":%s,"has_confirm_dialog":%s,"popups":[%s]}} $connected $open $count $dialog [join $popups ,]]
            }
            v2:start {
                if {[llength $starts] != 1} {error start}
                v2_guard
                event generate [lindex $starts 0] <Button-1> -x 50 -y 50
                return started
            }
            v2:confirm - v2:cancel {
                set action [string range $op 3 end]
                set buttons [set $action]
                if {[llength $buttons] != 1} {error dialog}
                if {$action eq "confirm"} {v2_guard}
                [lindex $buttons 0] invoke
                return $action
            }
            default {
                if {[regexp {^v2:set_dreamfire:([1-6]):([0-9])$} $op -> slot val]} {
                    v2_guard
                    set spins {}
                    foreach row $rows {
                        lassign $row w cls x y
                        if {$cls eq "Spinbox"} {lappend spins [list $x $w]}
                    }
                    set spins [lsort -integer -index 0 $spins]
                    if {[llength $spins] != 6} {error "spinboxes [llength $spins]"}
                    set sp [lindex [lindex $spins [expr {$slot - 1}]] 1]
                    $sp set $val
                    return [$sp get]
                }
                if {[regexp {^v2:set_ignore_bond:([1-6]):([01])$} $op -> slot flag]} {
                    v2_guard
                    set refy -1
                    foreach row $rows {
                        lassign $row w cls x y width height label
                        if {$cls eq "Label" && $label eq "1号"} {set refy $y; break}
                    }
                    if {$refy < 0} {error ignore_label}
                    set cbs {}
                    foreach row $rows {
                        lassign $row w cls x y
                        if {$cls eq "Checkbutton" && abs($y - $refy) < 12} {lappend cbs [list $x $w]}
                    }
                    set cbs [lsort -integer -index 0 $cbs]
                    if {[llength $cbs] != 6} {error "checkbuttons [llength $cbs]"}
                    set cb [lindex [lindex $cbs [expr {$slot - 1}]] 1]
                    if {$flag eq "1"} {$cb deselect; $cb invoke} else {$cb select; $cb invoke}
                    return $flag
                }
                if {![regexp {^v2:set_count:(0|[1-9][0-9]{0,3})$} $op -> number]} {error unsupported}
                if {[llength $panels] != 1} {error panel}
                set e [v2_entry $rows $panels]
                if {$e eq ""} {
                    set a [lindex $panels 0]
                    if {![string match *showDetaiSetting* [bind $a <Button-1>]]} {error binding}
                    event generate $a <Button-1> -x 42 -y 25
                    update idletasks
                    set e [v2_entry [tree .] $panels]
                    if {$e eq ""} {error entry}
                }
                v2_guard
                $e delete 0 end
                $e insert 0 $number
                return [$e get]
            }
        }
    }
    proc dispatch {op} {
        variable base
        variable channel
        if {[string match v2:* $op]} {return [v2_dispatch $op]}
        if {$op eq "tree"} {return [join [tree .] "\n"]}
        if {$op eq "version"} {return P41}
        if {$op ne "read" && [file exists [file join $base runtime stop]]} {error stopped}
        set token [pid]
        set number 1
        if {[regexp {^p41:([a-f0-9]{32}):([1-9][0-9]{0,2}):(one|preview|cancel|confirm)$} $op -> key number action]} {
            set token "p41-$key"
            set op $action
        }
        set starts {}
        set panels {}
        foreach row [tree .] {
            lassign $row w cls
            if {$cls ne "Label"} continue
            if {[string match *startScript* [bind $w <Button-1>]]} {lappend starts $w}
            if {[$w cget -text] eq "刷本次数"} {lappend panels $w}
        }
        if {[llength $starts]!=1 || [llength $panels]!=1} {error ambiguous}
        set a [lindex $panels 0]
        set b [lindex $starts 0]
        if {![winfo ismapped $a] || ![winfo ismapped $b]} {error hidden}
        switch -exact -- $op {
            panel {
                if {![string match *showDetaiSetting* [bind $a <Button-1>]]} {error binding}
                event generate $a <Button-1> -x 42 -y 25
                return panel
            }
            one - read - preview - cancel - confirm {
                set candidates {}
                foreach row [tree .] {
                    lassign $row w cls x y width height
                    if {$cls eq "Entry" && abs($y-[winfo rooty $a]) < 20 && abs($x-[winfo rootx $a]-90) < 20} {lappend candidates $w}
                }
                if {[llength $candidates] != 1} {error "entry $candidates"}
                set e [lindex $candidates 0]
                if {$op in {cancel confirm}} {
                    set buttons {}
                    foreach row [tree .] {
                        lassign $row w cls
                        if {$cls ne "Button" || ![string match .!assistreport* $w]} continue
                        if {[$w cget -text] eq [expr {$op eq "confirm" ? "确认开始" : "返回设置"}]} {lappend buttons $w}
                    }
                    if {[llength $buttons] != 1 || [$e get] ne $number} {error dialog}
                    if {$op eq "confirm"} {
                        set permit [file join $channel $token.once]
                        if {![file exists $permit] || [file exists [file join $base runtime stop]]} {error denied}
                        file rename $permit [file join $channel $token.used]
                    }
                    [lindex $buttons 0] invoke
                    return $op
                }
                if {$op eq "one"} {
                    $e delete 0 end
                    $e insert 0 $number
                }
                if {$op eq "preview"} {
                    if {[$e get] ne $number || ![string match *startScript* [bind $b <Button-1>]]} {error unsafe}
                    if {![file exists [file join $channel $token.armed]]} {error unarmed}
                    file delete [file join $channel $token.armed]
                    event generate $b <Button-1> -x 50 -y 50
                    return preview
                }
                return [$e get]
            }
            default {error unsupported}
        }
    }
    proc tick {} {
        variable channel
        set req [file join $channel [pid].request]
        if {[winfo ismapped .] && [winfo width .] == 800 && [file exists $req]} {
            if {[catch {
                set f [open $req r]
                set op [gets $f]
                close $f
                file delete $req
                set out [file join $channel [pid].reply]
                set rc [catch {dispatch $op} value]
                set f [open $out.tmp w]
                fconfigure $f -encoding utf-8
                puts $f "$rc\n$value"
                close $f
                file rename -force $out.tmp $out
            }]} {return}
        }
        after 150 ::guardian::tick
    }
    after 1000 ::guardian::tick
}
