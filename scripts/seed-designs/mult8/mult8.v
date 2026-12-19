module mult8 (
    input  wire        clk,
    input  wire        rst_n,
    input  wire [7:0]  a,
    input  wire [7:0]  b,
    output reg  [15:0] p
);
    reg [7:0] ra, rb;
    always @(posedge clk) begin
        if (!rst_n) begin ra <= 8'd0; rb <= 8'd0; p <= 16'd0; end
        else begin ra <= a; rb <= b; p <= ra * rb; end
    end
endmodule
