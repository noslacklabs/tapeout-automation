// pwm_top: 4-bit PWM: pwm_out is high for duty of every 16 ticks of clk/2; period_done pulses once per period.
module pwm_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] duty,
    output reg        pwm_out,
    output reg        period_done
);
    reg       div;
    reg [3:0] phase;
    always @(posedge clk) begin
        if (!rst_n) begin
            div <= 1'b0; phase <= 4'd0; pwm_out <= 1'b0; period_done <= 1'b0;
        end else begin
            div <= ~div;
            period_done <= 1'b0;
            if (div) begin
                phase <= phase + 4'd1;
                period_done <= (phase == 4'd15);
            end
            pwm_out <= (phase < duty);
        end
    end
endmodule
