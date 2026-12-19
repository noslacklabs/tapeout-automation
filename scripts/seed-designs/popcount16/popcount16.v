module popcount16 (
    input  wire        clk,
    input  wire        rst_n,
    input  wire [15:0] x,
    output reg  [4:0]  count
);
    integer i;
    reg [4:0] n;
    always @(*) begin
        n = 5'd0;
        for (i = 0; i < 16; i = i + 1) n = n + x[i];
    end
    always @(posedge clk) begin
        if (!rst_n) count <= 5'd0;
        else count <= n;
    end
endmodule
