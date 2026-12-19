`timescale 1ns/1ps
module fifo4_tb;
    reg clk = 1'b0, rst_n = 1'b0, push = 1'b0, pop = 1'b0;
    reg [7:0] din = 0;
    wire [7:0] dout;
    wire full, empty;
    integer i, ok;
    fifo4 dut (.clk(clk), .rst_n(rst_n), .push(push), .pop(pop), .din(din), .dout(dout), .full(full), .empty(empty));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(empty === 1'b1 && full === 1'b0, "after reset the FIFO is empty and not full");
        rst_n = 1'b1; push = 1'b1;
        for (i = 0; i < 4; i = i + 1) begin din = 8'h10 + i; step; end
        din = 8'hEE; step; push = 1'b0;
        check(full === 1'b1 && empty === 1'b0, "four pushes make it full");
        ok = 1;
        for (i = 0; i < 4; i = i + 1) begin
            if (dout !== 8'h10 + i) ok = 0;
            pop = 1'b1; step; pop = 1'b0;
        end
        check(ok && empty === 1'b1, "pops return the data in order");
        pop = 1'b1; step; pop = 1'b0;
        check(empty === 1'b1 && full === 1'b0, "a pop when empty is ignored");
        $finish;
    end
endmodule
