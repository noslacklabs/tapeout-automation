`timescale 1ns/1ps
module lfsr16_tb;
    reg clk = 1'b0, rst_n = 1'b0, en = 1'b0, load = 1'b0;
    reg [7:0] seed = 8'h00;
    wire [7:0] q;
    wire msb;
    reg [15:0] m;
    integer i, ok;
    lfsr16 dut (.clk(clk), .rst_n(rst_n), .en(en), .load(load), .seed(seed), .q(q), .msb(msb));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(q === 8'hE1 && msb === 1'b1, "after reset the state is 0xACE1");
        rst_n = 1'b1; seed = 8'h3C; load = 1'b1; step; load = 1'b0;
        check(q === 8'hC3 && msb === 1'b0, "load copies the seed into the state");
        m = 16'h3CC3; en = 1'b1; ok = 1;
        for (i = 0; i < 40; i = i + 1) begin
            step;
            m = {m[14:0], m[15] ^ m[13] ^ m[12] ^ m[10]};
            if (q !== m[7:0] || msb !== m[15]) ok = 0;
        end
        check(ok, "enabled, it steps through the maximal-length sequence");
        en = 1'b0; step; step; step;
        check(q === m[7:0] && msb === m[15], "disabled, the state holds");
        $finish;
    end
endmodule
