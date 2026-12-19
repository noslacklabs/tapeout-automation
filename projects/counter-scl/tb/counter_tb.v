// Self-checking test for the starter design. Prints one "PASS:" or "FAIL:" line per case;
// chipflow compares the PASS count with verification.rtl_tests.expected_passes. Outputs are
// sampled half a cycle after the edge so the test also holds on the routed netlist with delays.
`timescale 1ns/1ps
module counter_tb;
    reg clk = 1'b0, rst_n = 1'b0, en = 1'b0;
    wire [3:0] count;
    wire wrap;
    integer i;
    counter dut (.clk(clk), .rst_n(rst_n), .en(en), .count(count), .wrap(wrap));
    always #50 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input ok, input [8*24-1:0] name); begin
        if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s (count=%0d wrap=%b)", name, count, wrap);
    end endtask
    initial begin
        step; step;
        check(count == 4'd0, "synchronous reset");
        rst_n = 1'b1; step; step;
        check(count == 4'd0, "hold when disabled");
        en = 1'b1;
        for (i = 0; i < 5; i = i + 1) step;
        check(count == 4'd5, "counts when enabled");
        for (i = 5; i < 15; i = i + 1) step;
        check(count == 4'd15 && wrap == 1'b1, "wrap flag at 15");
        $finish;
    end
endmodule
