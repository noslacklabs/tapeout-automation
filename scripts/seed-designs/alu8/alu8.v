module alu8 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [1:0] op,
    input  wire [7:0] a,
    input  wire [7:0] b,
    output reg  [7:0] y,
    output reg        zero
);
    reg [7:0] r;
    always @(*) begin
        case (op)
            2'd0: r = a + b;
            2'd1: r = a - b;
            2'd2: r = a & b;
            default: r = a ^ b;
        endcase
    end
    always @(posedge clk) begin
        if (!rst_n) begin y <= 8'd0; zero <= 1'b1; end
        else begin y <= r; zero <= (r == 8'd0); end
    end
endmodule
