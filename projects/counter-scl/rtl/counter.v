// Starter design written by `chipflow init`: a counter with enable and a wrap flag.
// Replace it with your own RTL and update chip.toml (ports, clock, reset, tests).
module counter (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       en,
    output reg  [3:0] count,
    output wire       wrap
);
    always @(posedge clk) begin
        if (!rst_n) count <= 4'd0;
        else if (en) count <= count + 4'd1;
    end
    assign wrap = en & (&count);
endmodule
