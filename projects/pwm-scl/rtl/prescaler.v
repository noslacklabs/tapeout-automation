// Clock-enable prescaler: `tick` is high for one clock every DIV clocks.
module prescaler #(parameter DIV = 2) (
    input  wire clk,
    input  wire rst_n,
    output reg  tick
);
    localparam W = (DIV <= 2) ? 1 : $clog2(DIV);
    reg [W-1:0] count;
    always @(posedge clk) begin
        if (!rst_n) begin
            count <= {W{1'b0}};
            tick  <= 1'b0;
        end else if (count == DIV - 1) begin
            count <= {W{1'b0}};
            tick  <= 1'b1;
        end else begin
            count <= count + 1'b1;
            tick  <= 1'b0;
        end
    end
endmodule
