`timescale 1ns/1ps
module pwm_top_tb;
    reg clk = 1'b0;
    reg rst_n = 1'b0;
    reg [3:0] duty = 0;
    wire pwm_out;
    wire period_done;
    integer i, high, pulses;
    pwm_top dut (.clk(clk), .rst_n(rst_n), .duty(duty), .pwm_out(pwm_out), .period_done(period_done));
    always #10 clk = ~clk;
    task step; begin @(posedge clk); @(negedge clk); end endtask
    task check(input ok, input [8*64-1:0] name); begin
        if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        check(pwm_out === 1'b0 && period_done === 1'b0, "after reset pwm_out and period_done are 0");
        rst_n = 1'b1;
        high = 0; for (i = 0; i < 32; i = i + 1) begin step; high = high + pwm_out; end
        check(high == 0, "duty 0 keeps pwm_out low for a whole period");
        duty = 4'd8; step; step;
        high = 0; for (i = 0; i < 32; i = i + 1) begin step; high = high + pwm_out; end
        check(high == 16, "duty 8 keeps pwm_out high for 8 of 16 ticks");
        pulses = 0; for (i = 0; i < 64; i = i + 1) begin step; pulses = pulses + period_done; end
        check(pulses == 2, "period_done pulses once every 16 ticks");
        $finish;
    end
endmodule
