module mac8 (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        valid,
    input  wire        clear,
    input  wire [7:0]  a,
    input  wire [7:0]  b,
    output reg  [19:0] acc
);
    always @(posedge clk) begin
        if (!rst_n || clear) acc <= 20'd0;
        else if (valid) acc <= acc + a * b;
    end
endmodule
