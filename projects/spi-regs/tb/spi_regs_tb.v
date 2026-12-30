// Self-checking test for spi_regs, usable on the RTL and on a gate-level netlist (it only uses the ports).
// Acts as an SPI mode 0 controller at the fastest allowed rate, clk/8, not aligned with clk.
// Prints one PASS/FAIL line per behaviour.
`timescale 1ns/1ps
module spi_regs_tb;
    parameter real HALF = 10.0;               // half the chip.toml clock period, in ns
    real spi_half;
    reg clk = 1'b0, rst_n = 1'b0, sclk = 1'b0, cs_n = 1'b1, mosi = 1'b0;
    reg [7:0] gpi = 8'h00;
    wire miso, miso_oe, pwm;
    wire [7:0] gpo;
    spi_regs dut (.clk(clk), .rst_n(rst_n), .sclk(sclk), .cs_n(cs_n), .mosi(mosi), .miso(miso), .miso_oe(miso_oe),
        .gpi(gpi), .gpo(gpo), .pwm(pwm));
    always #(HALF) clk = ~clk;

    integer errors, i, j, b, highs;
    reg [7:0] got, expected;
    task verdict(input [8*56-1:0] what); begin
        if (errors == 0) $display("PASS: %0s", what);
        else             $display("FAIL: %0s (%0d errors)", what, errors);
        errors = 0;
    end endtask

    task select;   begin cs_n = 1'b0; #(spi_half*2); end endtask
    task deselect; begin #(spi_half) cs_n = 1'b1; #(spi_half*2); end endtask
    task bits(input [7:0] out, input integer count); begin      // sends the top count bits, fills got
        got = 8'h00;
        for (b = 7; b > 7 - count; b = b - 1) begin
            mosi = out[b];
            #(spi_half) got[b] = miso; sclk = 1'b1;             // the controller samples on the rising edge
            #(spi_half) sclk = 1'b0;
        end
    end endtask
    task write(input [3:0] a, input [7:0] v); begin select; bits({4'h8, a}, 8); bits(v, 8); deselect; end endtask
    task expect_reg(input [3:0] a, input [7:0] v); begin
        select; bits({4'h0, a}, 8); bits(8'hff, 8); deselect;
        if (got !== v) errors = errors + 1;
    end endtask
    task check_gpo(input [7:0] v); begin @(negedge clk) if (gpo !== v) errors = errors + 1; #3.7; end endtask
    task check_duty(input [7:0] duty); begin
        repeat (4) @(negedge clk);
        highs = 0;
        repeat (256) @(negedge clk) if (pwm === 1'b1) highs = highs + 1; else if (pwm !== 1'b0) errors = errors + 1;
        if (highs !== duty) errors = errors + 1;
        #3.7;
    end endtask

    initial begin #(HALF*600000.0) $display("FAIL: the test took too long"); $finish; end

    initial begin
        errors = 0; spi_half = 8.0 * HALF;
        repeat (4) @(negedge clk);
        rst_n = 1'b1;
        #3.7;                                  // SPI edges stay away from the clk edges by a drifting amount
        check_gpo(8'h00);
        if (miso_oe !== 1'b0) errors = errors + 1;
        for (i = 0; i < 8; i = i + 1) expect_reg(i, 8'h00);
        verdict("registers are 0 after reset");

        for (i = 0; i < 8; i = i + 1) begin write(i, 8'h96 ^ (i*8'h1d)); #(1.3*i); end
        for (i = 7; i >= 0; i = i - 1) begin expect_reg(i, 8'h96 ^ (i*8'h1d)); #(1.7*i); end
        verdict("each register keeps its own value");

        for (i = 0; i < 256; i = i + 1) begin write(4'd5, i); expect_reg(4'd5, i); end
        verdict("every byte value is written and read back");

        write(4'd0, 8'hc5); check_gpo(8'hc5);
        write(4'd0, 8'h3a); check_gpo(8'h3a);
        select; bits(8'h80, 8); bits(8'hf0, 7); check_gpo(8'h3a); deselect; check_gpo(8'h3a);
        verdict("outputs follow register 0, whole bytes only");

        select; bits(8'h82, 8); for (i = 0; i < 6; i = i + 1) bits(8'h20 + 3*i, 8); deselect;
        select; bits(8'h02, 8);
        for (i = 0; i < 6; i = i + 1) begin bits(8'h00, 8); if (got !== 8'h20 + 3*i) errors = errors + 1; end
        deselect;
        verdict("burst write and read step through the addresses");

        select; bits(8'h8f, 8); bits(8'h11, 8); bits(8'h77, 8); deselect;       // 15, then wraps to 0
        check_gpo(8'h77);
        select; bits(8'h0f, 8); bits(8'h00, 8); if (got !== 8'h00) errors = errors + 1;
        bits(8'h00, 8); if (got !== 8'h77) errors = errors + 1; deselect;
        verdict("address wraps from 15 to 0");

        gpi = 8'he1; #(HALF*8) expect_reg(4'd8, 8'he1);
        gpi = 8'h1e; #(HALF*8) expect_reg(4'd8, 8'h1e);
        expect_reg(4'd9, 8'h5a);
        for (i = 8; i < 16; i = i + 1) write(i, 8'hff);
        expect_reg(4'd8, 8'h1e); expect_reg(4'd9, 8'h5a);
        for (i = 10; i < 16; i = i + 1) expect_reg(i, 8'h00);
        expect_reg(4'd0, 8'h77); expect_reg(4'd2, 8'h20); expect_reg(4'd7, 8'h2f);
        verdict("inputs, identification and read only addresses");

        write(4'd3, 8'h80); expect_reg(4'd2, 8'h20);     // leaves a 1 as the next bit to send
        cs_n = 1'b1; #(spi_half*2);            // traffic for another device on the same bus
        bits(8'h80, 8); bits(8'h99, 8);
        if (miso !== 1'b0 || miso_oe !== 1'b0) errors = errors + 1;
        check_gpo(8'h77);
        select; if (miso_oe !== 1'b1) errors = errors + 1;
        bits(8'h09, 5); deselect;              // an address byte cut short, then a normal read
        if (miso_oe !== 1'b0) errors = errors + 1;
        expect_reg(4'd9, 8'h5a);
        verdict("deselected traffic and cut frames are ignored");

        write(4'd1, 8'd0);   check_duty(8'd0);
        write(4'd1, 8'd1);   check_duty(8'd1);
        write(4'd1, 8'd100); check_duty(8'd100);
        write(4'd1, 8'd255); check_duty(8'd255);
        verdict("PWM is high for duty of 256 clocks");

        select; bits(8'h82, 8); bits(8'hf0, 4);
        @(negedge clk) rst_n = 1'b0; repeat (3) @(negedge clk); 
        if (gpo !== 8'h00 || miso_oe !== 1'b0) errors = errors + 1;
        cs_n = 1'b1; repeat (2) @(negedge clk); rst_n = 1'b1; #(spi_half + 3.7);
        for (i = 0; i < 8; i = i + 1) expect_reg(i, 8'h00);
        write(4'd3, 8'h6d); expect_reg(4'd3, 8'h6d);
        verdict("reset in the middle of a frame clears everything");
        $finish;
    end
endmodule
