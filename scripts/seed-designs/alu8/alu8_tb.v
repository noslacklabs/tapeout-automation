`timescale 1ns/1ps
module alu8_tb;
    reg clk = 1'b0, rst_n = 1'b0;
    reg [1:0] op = 0;
    reg [7:0] a = 0, b = 0;
    wire [7:0] y;
    wire zero;
    integer ok;
    alu8 dut (.clk(clk), .rst_n(rst_n), .op(op), .a(a), .b(b), .y(y), .zero(zero));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(y === 8'd0 && zero === 1'b1, "after reset y is 0 and zero is 1");
        rst_n = 1'b1; ok = 1;
        op = 0; a = 200; b = 100; step; if (y !== 8'd44) ok = 0;
        op = 1; a = 5; b = 9; step; if (y !== 8'd252) ok = 0;
        check(ok, "add and subtract wrap modulo 256");
        ok = 1;
        op = 2; a = 8'hF0; b = 8'h3C; step; if (y !== 8'h30) ok = 0;
        op = 3; step; if (y !== 8'hCC) ok = 0;
        check(ok, "and and xor work bit by bit");
        ok = 1;
        op = 3; a = 8'h5A; b = 8'h5A; step; if (y !== 8'd0 || zero !== 1'b1) ok = 0;
        op = 0; a = 1; b = 0; step; if (zero !== 1'b0) ok = 0;
        check(ok, "zero is 1 exactly when y is 0");
        $finish;
    end
endmodule
