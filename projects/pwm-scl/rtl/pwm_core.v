// PWM period counter and comparator, advanced by the prescaler's tick.
// pwm_out is high for `duty` of every 2**WIDTH ticks; period_done marks the last tick of a period.
module pwm_core #(parameter WIDTH = 4) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             tick,
    input  wire [WIDTH-1:0] duty,
    output reg              pwm_out,
    output reg              period_done
);
    reg [WIDTH-1:0] phase;
    always @(posedge clk) begin
        if (!rst_n) begin
            phase       <= {WIDTH{1'b0}};
            pwm_out     <= 1'b0;
            period_done <= 1'b0;
        end else begin
            period_done <= 1'b0;
            if (tick) begin
                pwm_out     <= (phase < duty);
                period_done <= &phase;
                phase       <= phase + 1'b1;
            end
        end
    end
endmodule
