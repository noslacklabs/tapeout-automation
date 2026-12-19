`timescale 1ns/1ps
module uart_tx_tb;
    reg clk = 1'b0, rst_n = 1'b0, start = 1'b0;
    reg [7:0] data = 8'h00;
    wire tx, busy;
    integer i, ok;
    uart_tx dut (.clk(clk), .rst_n(rst_n), .start(start), .data(data), .tx(tx), .busy(busy));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(tx === 1'b1 && busy === 1'b0, "after reset tx is high and busy is low");
        rst_n = 1'b1; step;
        data = 8'hA5; start = 1'b1; step; start = 1'b0;
        check(tx === 1'b0 && busy === 1'b1, "start sends a low start bit and raises busy");
        ok = 1;
        for (i = 0; i < 8; i = i + 1) begin
            step; step; step; step;
            if (tx !== data[i]) ok = 0;
        end
        check(ok, "the data bits follow LSB first, 4 cycles each");
        step; step; step; step;
        ok = (tx === 1'b1) && (busy === 1'b1);
        step; step; step; step;
        check(ok && tx === 1'b1 && busy === 1'b0, "a high stop bit ends the frame and busy falls");
        $finish;
    end
endmodule
