// 4-bit PWM: duty/16 of each period, period = 16 prescaled ticks = 32 clocks.
// The same three files build on both targets (projects/pwm-ihp and projects/pwm-scl).
module pwm_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] duty,
    output wire       pwm_out,
    output wire       period_done
);
    wire tick;
    prescaler #(.DIV(2)) u_prescaler (.clk(clk), .rst_n(rst_n), .tick(tick));
    pwm_core #(.WIDTH(4)) u_core (.clk(clk), .rst_n(rst_n), .tick(tick), .duty(duty),
                                  .pwm_out(pwm_out), .period_done(period_done));
endmodule
