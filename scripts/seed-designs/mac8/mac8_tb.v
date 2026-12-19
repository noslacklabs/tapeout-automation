`timescale 1ns/1ps
module mac8_tb;
    reg clk = 1'b0, rst_n = 1'b0, valid = 1'b0, clear = 1'b0;
    reg [7:0] a = 0, b = 0;
    wire [19:0] acc;
    reg [19:0] m;
    integer i;
    mac8 dut (.clk(clk), .rst_n(rst_n), .valid(valid), .clear(clear), .a(a), .b(b), .acc(acc));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(acc === 20'd0, "after reset acc is 0");
        rst_n = 1'b1; valid = 1'b1; a = 7; b = 6; step; valid = 1'b0;
        check(acc === 20'd42, "one valid 7 times 6 gives 42");
        m = 20'd42; valid = 1'b1;
        for (i = 0; i < 20; i = i + 1) begin
            a = 8'd250 - i; b = 8'd255 - 2 * i; m = m + a * b; step;
        end
        valid = 1'b0;
        check(acc === m, "products accumulate and wrap at 20 bits");
        clear = 1'b1; step; clear = 1'b0;
        check(acc === 20'd0, "clear zeroes the accumulator");
        $finish;
    end
endmodule
