`timescale 1ns/1ps
module popcount16_tb;
    reg clk = 1'b0, rst_n = 1'b0;
    reg [15:0] x = 0;
    wire [4:0] count;
    integer i, j, ok, n;
    popcount16 dut (.clk(clk), .rst_n(rst_n), .x(x), .count(count));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(count === 5'd0, "after reset count is 0");
        rst_n = 1'b1; x = 16'hFFFF; step;
        check(count === 5'd16, "all ones gives 16");
        x = 16'h0400; step;
        check(count === 5'd1, "a single one gives 1");
        ok = 1;
        for (i = 0; i < 24; i = i + 1) begin
            x = (i * 16'h9E37 + 16'h1234) & 16'hFFFF; step;
            n = 0; for (j = 0; j < 16; j = j + 1) n = n + x[j];
            if (count !== n) ok = 0;
        end
        check(ok, "a run of inputs matches a reference model");
        $finish;
    end
endmodule
