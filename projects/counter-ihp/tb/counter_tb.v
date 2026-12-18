// Self-checking RTL test. Prints exactly one "PASS:" or "FAIL:" line per case;
// chipflow counts them against verification.rtl_tests.expected_passes.
`timescale 1ns/1ps
module counter_tb;
    reg tick = 1'b0, rst_n = 1'b0, en = 1'b0;
    wire [7:0] count;
    wire wrap;
    integer i;
    counter #(.WIDTH(8)) dut (.tick(tick), .rst_n(rst_n), .en(en), .count(count), .wrap(wrap));
    always #10 tick = ~tick;
    task step; begin @(posedge tick); #1; end endtask
    task check(input ok, input [8*24-1:0] name); begin
        if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s (count=%0d wrap=%b)", name, count, wrap);
    end endtask
    initial begin
        step; step;
        check(count == 8'd0, "synchronous reset");
        rst_n = 1'b1; step; step;
        check(count == 8'd0, "hold when disabled");
        en = 1'b1;
        for (i = 0; i < 10; i = i + 1) step;
        check(count == 8'd10, "counts when enabled");
        for (i = 10; i < 255; i = i + 1) step;
        check(count == 8'd255 && wrap == 1'b1, "wrap flag at 255");
        $finish;
    end
endmodule
