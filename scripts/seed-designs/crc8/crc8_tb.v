`timescale 1ns/1ps
module crc8_tb;
    reg clk = 1'b0, rst_n = 1'b0, valid = 1'b0, clear = 1'b0;
    reg [7:0] data = 0;
    wire [7:0] crc;
    integer i;
    reg [7:0] held;
    crc8 dut (.clk(clk), .rst_n(rst_n), .valid(valid), .clear(clear), .data(data), .crc(crc));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input c, input [8*64-1:0] name); begin
        if (c) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(crc === 8'h00, "after reset crc is 0");
        rst_n = 1'b1; valid = 1'b1;
        for (i = 1; i <= 9; i = i + 1) begin data = 8'h30 + i; step; end   // ASCII "123456789"
        valid = 1'b0;
        check(crc === 8'hF4, "the CRC of the bytes 1 to 9 matches the reference");
        held = crc; data = 8'hFF; step; step;
        check(crc === held, "bytes without valid leave the crc unchanged");
        clear = 1'b1; step; clear = 1'b0;
        check(crc === 8'h00, "clear sets the crc back to 0");
        $finish;
    end
endmodule
