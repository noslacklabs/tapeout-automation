`timescale 1ns/1ps
module mult8_tb;
    reg clk = 1'b0, rst_n = 1'b0;
    reg [7:0] a = 0, b = 0;
    wire [15:0] p;
    reg [15:0] want [0:31];
    integer i, ok;
    mult8 dut (.clk(clk), .rst_n(rst_n), .a(a), .b(b), .p(p));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(p === 16'd0, "after reset p is 0");
        rst_n = 1'b1; a = 3; b = 5; step; step;
        check(p === 16'd15, "3 times 5 gives 15 two cycles later");
        a = 255; b = 255; step; step;
        check(p === 16'd65025, "255 times 255 gives 65025");
        ok = 1;
        for (i = 0; i < 32; i = i + 1) begin
            a = (i * 37 + 11) & 8'hff; b = (i * 101 + 7) & 8'hff; want[i] = a * b; step;
            if (i >= 1 && p !== want[i - 1]) ok = 0;
        end
        check(ok, "a run of products matches a reference model");
        $finish;
    end
endmodule
