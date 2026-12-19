// Self-checking test for pwm_top, run on the RTL and on the routed netlist with SDF delays.
// For each duty value it counts the clocks pwm_out is high between two period_done pulses
// (one full period, 32 clocks) and expects duty * 2 (DIV = 2). Prints one PASS/FAIL line per case.
`timescale 1ns/1ps
module pwm_tb;
    parameter real HALF = 50.0;  // half the chip.toml clock period, in ns
    reg clk = 1'b0, rst_n = 1'b0;
    reg [3:0] duty = 4'd0;
    wire pwm_out, period_done;
    integer highs, clocks;
    pwm_top dut (.clk(clk), .rst_n(rst_n), .duty(duty), .pwm_out(pwm_out), .period_done(period_done));
    always #(HALF) clk = ~clk;

    task wait_period_done; begin
        @(negedge clk);
        while (period_done !== 1'b1) @(negedge clk);
    end endtask

    task measure(input [3:0] value); begin
        duty = value;
        wait_period_done;           // let the new duty take effect for a whole period
        wait_period_done;
        highs = 0; clocks = 0;
        @(negedge clk);
        while (period_done !== 1'b1) begin
            clocks = clocks + 1;
            if (pwm_out === 1'b1) highs = highs + 1;
            @(negedge clk);
        end
        clocks = clocks + 1;
        if (pwm_out === 1'b1) highs = highs + 1;
        if (highs == value * 2 && clocks == 32)
            $display("PASS: duty %0d gives %0d of 32 clocks high", value, highs);
        else
            $display("FAIL: duty %0d gives %0d of %0d clocks high, expected %0d of 32", value, highs, clocks, value * 2);
    end endtask

    initial begin
        repeat (3) @(posedge clk);
        @(negedge clk) rst_n = 1'b1;
        measure(4'd0);
        measure(4'd1);
        measure(4'd5);
        measure(4'd15);
        $finish;
    end
endmodule
