module lfsr16 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       en,
    input  wire       load,
    input  wire [7:0] seed,
    output wire [7:0] q,
    output wire       msb
);
    reg [15:0] s;
    wire fb = s[15] ^ s[13] ^ s[12] ^ s[10];
    always @(posedge clk) begin
        if (!rst_n) s <= 16'hACE1;
        else if (load) s <= {seed, ~seed};
        else if (en) s <= {s[14:0], fb};
    end
    assign q = s[7:0];
    assign msb = s[15];
endmodule
