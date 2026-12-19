module crc8 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       valid,
    input  wire       clear,
    input  wire [7:0] data,
    output reg  [7:0] crc
);
    function [7:0] next(input [7:0] c, input [7:0] d);
        integer i;
        reg [7:0] x;
        begin
            x = c ^ d;
            for (i = 0; i < 8; i = i + 1)
                x = x[7] ? {x[6:0], 1'b0} ^ 8'h07 : {x[6:0], 1'b0};
            next = x;
        end
    endfunction
    always @(posedge clk) begin
        if (!rst_n || clear) crc <= 8'h00;
        else if (valid) crc <= next(crc, data);
    end
endmodule
